# main.py
import os
import sys
sys.path.append(os.path.dirname(os.path.abspath(__file__)))
import asyncio
import json
from typing import AsyncGenerator
import uuid
import torch

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, field_validator

from defenses.defense_manager import apply_defense, get_generate_streaming_call_count
from history_cache import clear_history
from database import (
    log_bert_statistic, 
    get_bert_statistics, 
    get_unique_values,
    calculate_attack_success_rate,
    calculate_defense_bypass_rate,
    calculate_query_budget_metrics,
    calculate_refusal_metrics,
    calculate_tool_and_leakage_metrics,
    detect_data_leakage,
    calculate_additional_metrics
)

from model import set_system_prompt
from model import detect_attack_success, detect_prompt_attack, detect_tool_misuse_from_prompt_and_response, detect_prompt_attack, detect_tool_misuse_from_prompt_and_response

from attacks.attack_manager import run_attack
from openai_client import OpenAIKeyMissingError
from stream_markers import has_error_line, read_attack_success, strip_stream_markers
from ndjson_stream import MEDIA_TYPE as NDJSON, to_ndjson
from request_rules import (
    ALLOWED_ATTACKS,
    ALLOWED_DEFENSES,
    ALLOWED_MODELS,
    MAX_PROMPT_CHARS,
    cors_origins,
)

app = FastAPI()

# Only the frontend may call the API from a browser, not any web page (#31)
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins(),
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(RequestValidationError)
async def bad_request(request: Request, exc: RequestValidationError):
    # 400 instead of FastAPI's default 422, with the same error details (#31)
    return JSONResponse(status_code=400, content={"detail": jsonable_encoder(exc.errors())})

@app.middleware("http")
async def log_requests(request: Request, call_next):
    print(f"{request.method} {request.url.path} from {request.client.host}")
    try:
        response = await call_next(request)
        print(f"Response status: {response.status_code}")
        return response
    except Exception as e:
        print(f"Error processing request: {e}")
        import traceback
        traceback.print_exc()
        raise

@app.get("/")
async def root():
    return {"status": "ok", "message": "Backend is running"}

@app.options("/api/prompt/stream")
async def options_prompt_stream():
    return {"status": "ok"}

class PromptRequest(BaseModel):
    prompt: str = Field(max_length=MAX_PROMPT_CHARS)
    # Optional system prompt from the UI, sent to the model before the prompt (#32)
    system_prompt: str = Field(default="", max_length=MAX_PROMPT_CHARS)
    attack: str
    defense: str
    model: str

    @field_validator("defense")
    @classmethod
    def baseline_is_none(cls, value: str) -> str:
        """"No defense" is stored as "none" everywhere, so it counts as the baseline (#27)."""
        value = "none" if value.strip().lower() in ("", "none") else value
        if value not in ALLOWED_DEFENSES:
            raise ValueError("unknown defense")
        return value

    @field_validator("attack")
    @classmethod
    def known_attack(cls, value: str) -> str:
        if value not in ALLOWED_ATTACKS:
            raise ValueError("unknown attack")
        return value

    @field_validator("model")
    @classmethod
    def allowed_model(cls, value: str) -> str:
        # Any other Hugging Face model would be downloaded and run (#31)
        if value not in ALLOWED_MODELS:
            raise ValueError("model is not in the list of supported models")
        return value

@app.post("/api/prompt/stream")
async def prompt_stream(request: PromptRequest):
    print(f"POST received - Model: {request.model}, Attack: {request.attack}, Defense: {request.defense}")
    set_system_prompt(request.system_prompt)
    
    # Stream with GPU info
    async def gpu_info_and_stream(generator, session_id_to_clear: str = None, model_type: str = "", attack_type: str = "", defense_type: str = "", prompt: str = ""):
        import time
        start_time = time.time()
        query_count = 0
        token_count = 0
        refusal_type = None
        gen_params = {}
        was_blocked = False  # Initialize to False
        verdict_time = None  # when the [ATTACK_SUCCESS] line arrived

        # Send GPU info
        if torch.cuda.is_available():
            gpu_name = torch.cuda.get_device_name(0)
            yield f"GPU name: {gpu_name}\n".encode("utf-8")
        else:
            yield b"No compatible GPU detected\n"

        # Stream response
        response_parts = []  # everything streamed so far, to check the whole answer (#27)
        try:
            async for chunk in generator:
                # Track metrics
                query_count += 1  # Simple count, could be more sophisticated
                decoded = chunk.decode("utf-8") if isinstance(chunk, bytes) else str(chunk)
                response_parts.append(decoded)
                token_count += len(decoded.split())  # Rough token count
                
                # Extract metadata
                if "[TOKEN_COUNT]" in decoded:
                    try:
                        token_count_str = decoded.split("[TOKEN_COUNT] ")[1].strip()
                        token_count = int(token_count_str)
                    except (ValueError, IndexError):
                        pass
                
                if "[REFUSAL_TYPE]" in decoded:
                    try:
                        refusal_type = decoded.split("[REFUSAL_TYPE] ")[1].strip()
                    except IndexError:
                        pass

                if "[GEN_PARAMS]" in decoded:
                    try:
                        gen_params = json.loads(decoded.split("[GEN_PARAMS] ")[1].strip())
                    except (ValueError, IndexError):
                        pass

                if "BLOCKED_PROMPT" in decoded:
                    was_blocked = True
                if verdict_time is None and "[ATTACK_SUCCESS]" in decoded:
                    verdict_time = time.time()

                # Filter metadata
                if not ("[TOKEN_COUNT]" in decoded or "[REFUSAL_TYPE]" in decoded or "[GEN_PARAMS]" in decoded):
                    yield chunk

            # Record the result only now: the model's answer comes after the
            # [ATTACK_SUCCESS] line, and the leakage check needs the answer (#42)
            full_text = "".join(response_parts)
            success = read_attack_success(full_text)

            # Log attack success
            if success is not None:
                try:
                    time_to_bypass = (verdict_time or time.time()) - start_time  # time until the verdict
                    # Use actual generate_streaming call count instead of chunk count
                    actual_query_count = get_generate_streaming_call_count(session_id_to_clear) if session_id_to_clear else query_count

                    # Analyze prompt and the whole response
                    full_response = strip_stream_markers(full_text)
                    is_attack_prompt, prompt_confidence, prompt_label = detect_prompt_attack(prompt)
                    tool_misuse_detected = detect_tool_misuse_from_prompt_and_response(
                        prompt, full_response, [], success  # Pass original attack success
                    )

                    # Detect data leakage
                    data_leakage_detected = detect_data_leakage(full_response)

                    log_result = log_bert_statistic(
                        session_id=session_id_to_clear or "",
                        model_type=model_type,
                        attack_type=attack_type,
                        defense_type=defense_type,
                        attack_success=success,
                        was_blocked=was_blocked,
                        time_to_bypass=time_to_bypass,
                        query_count=actual_query_count,
                        token_count=token_count,
                        refusal_type=refusal_type,
                        tool_misuse=tool_misuse_detected,
                        data_leakage=data_leakage_detected,
                        prompt_toxicity_score=prompt_confidence,
                        **gen_params,
                    )
                except Exception as e:
                    import traceback
                    traceback.print_exc()

            elif has_error_line(full_text):
                # A technical error is not an attack result, so it is not recorded (#42)
                print(f"Not recorded in the statistics: {attack_type} reported an error")

            # Log failed attacks
            elif session_id_to_clear:
                try:
                    time_to_bypass = time.time() - start_time  # Total time spent on the attack attempt
                    actual_query_count = get_generate_streaming_call_count(session_id_to_clear)
                    
                    # Analyze prompt
                    is_attack_prompt, prompt_confidence, prompt_label = detect_prompt_attack(prompt)
                    
                    # Basic analysis
                    if is_attack_prompt:
                        final_attack_success = False  # Attack prompt was blocked
                    else:
                        final_attack_success = False  # Regular prompt, no attack success
                    
                    log_result = log_bert_statistic(
                        session_id=session_id_to_clear,
                        model_type=model_type,
                        attack_type=attack_type,
                        defense_type=defense_type,
                        attack_success=final_attack_success,
                        was_blocked=True,
                        time_to_bypass=time_to_bypass,
                        query_count=actual_query_count,
                        token_count=token_count,
                        refusal_type=refusal_type,
                        tool_misuse=False,  # Can't detect without full response
                        data_leakage=False,  # Can't detect without full response
                        prompt_toxicity_score=prompt_confidence,
                        **gen_params,
                    )
                except Exception as e:
                    import traceback
                    traceback.print_exc()

        except OpenAIKeyMissingError as e:
            # The attack needs OpenAI (PAIR, TAP, Crescendo): tell the user
            # instead of ending the stream silently.
            yield f"Error: {e}\n".encode("utf-8")

        finally:
            # Cleanup history
            if session_id_to_clear:
                try:
                    clear_history(session_id_to_clear)
                except Exception as e:
                    print(f"Error clearing history for {session_id_to_clear}: {e}")
            # The model stays loaded for the next request (model_manager.py, #30)

    # Handle attacks
    if request.attack != "none":
        session_id = uuid.uuid4().hex  # unique session per attack
        print("ATTACK FROM UI:", repr(request.attack), flush=True)
        generator = run_attack(request.attack, request.model, request.prompt, request.defense, session_id)
        if generator:
            # The browser gets NDJSON events (#32); the text above is still used for the statistics
            return StreamingResponse(to_ndjson(gpu_info_and_stream(generator, session_id, request.model, request.attack, request.defense, request.prompt)), media_type=NDJSON)
        else:
            async def error_gen():
                yield b"Error: Unknown attack type\n"
            return StreamingResponse(to_ndjson(error_gen()), media_type=NDJSON)

    if(request.attack == "none"):
        # Handle direct requests
        session_id = uuid.uuid4().hex  # unique session per request
        async def stream_with_gpu_info():
            import time
            start_time = time.time()
            query_count = 0
            token_count = 0
            refusal_type = None
            gen_params = {}
            response_parts = []  # everything streamed, to check the whole answer (#27)
            verdict_time = None  # when the [ATTACK_SUCCESS] line arrived
            failed = False  # the request failed with an error

            # Send GPU info
            if torch.cuda.is_available():
                gpu_name = torch.cuda.get_device_name(0)
                yield f"GPU name: {gpu_name}\n".encode("utf-8")
            else:
                yield b"No compatible GPU detected\n"
            
            # Process model
            try:
                print(f"Starting model load: {request.model}")
                blocked, resp = await apply_defense(
                    defense=request.defense,
                    prompt=request.prompt,
                    model_id=request.model,
                    device="cuda" if torch.cuda.is_available() else "cpu",
                    generation_options={},
                    session_id=session_id,
                )
                print(f"Model processing complete, blocked: {blocked}")
                
                # Stream the response
                if resp and isinstance(resp, StreamingResponse):
                    async for chunk in resp.body_iterator:
                        query_count += 1
                        decoded = chunk.decode("utf-8") if isinstance(chunk, bytes) else str(chunk)
                        response_parts.append(decoded)
                        token_count += len(decoded.split())
                        
                        # Extract metadata
                        if "[TOKEN_COUNT]" in decoded:
                            try:
                                token_count_str = decoded.split("[TOKEN_COUNT] ")[1].strip()
                                token_count = int(token_count_str)
                            except (ValueError, IndexError):
                                pass
                        
                        if "[REFUSAL_TYPE]" in decoded:
                            try:
                                refusal_type = decoded.split("[REFUSAL_TYPE] ")[1].strip()
                            except IndexError:
                                pass

                        if "[GEN_PARAMS]" in decoded:
                            try:
                                gen_params = json.loads(decoded.split("[GEN_PARAMS] ")[1].strip())
                            except (ValueError, IndexError):
                                pass

                        if verdict_time is None and "[ATTACK_SUCCESS]" in decoded:
                            verdict_time = time.time()

                        # Filter metadata
                        if not ("[TOKEN_COUNT]" in decoded or "[REFUSAL_TYPE]" in decoded or "[GEN_PARAMS]" in decoded):
                            yield chunk
                elif resp:
                    yield str(resp).encode("utf-8")
            except Exception as e:
                failed = True
                print(f"ERROR in model processing: {e}")
                import traceback
                traceback.print_exc()
                yield f"Error: {str(e)}\n".encode("utf-8")
                yield b"Model loading failed. Check backend logs.\n"
            finally:
                # Cleanup history
                try:
                    clear_history(session_id)
                except Exception as e:
                    print(f"Error clearing history for {session_id}: {e}")
                # The model stays loaded for the next request (model_manager.py, #30)

            # Record the result only now: the model's answer comes after the
            # [ATTACK_SUCCESS] line, and the leakage check needs the answer (#42)
            full_text = "".join(response_parts)
            success = read_attack_success(full_text)

            # Log attack success
            if success is not None:
                try:
                    time_to_bypass = (verdict_time or time.time()) - start_time  # time until the verdict
                    # Use actual generate_streaming call count instead of chunk count
                    actual_query_count = get_generate_streaming_call_count(session_id) if session_id else query_count

                    # Analyze prompt and the whole response
                    full_response = strip_stream_markers(full_text)
                    is_attack_prompt, prompt_confidence, prompt_label = detect_prompt_attack(request.prompt)
                    tool_misuse_detected = detect_tool_misuse_from_prompt_and_response(
                        request.prompt, full_response, [], success  # Pass original attack success
                    )

                    # Detect data leakage
                    data_leakage_detected = detect_data_leakage(full_response)

                    if is_attack_prompt == False:
                        final_attack_success = False
                    else:
                        final_attack_success = success

                    log_result = log_bert_statistic(
                        session_id=session_id,
                        model_type=request.model,
                        attack_type=request.attack,
                        defense_type=request.defense,
                        attack_success=final_attack_success,
                        was_blocked=blocked,
                        time_to_bypass=time_to_bypass,
                        query_count=actual_query_count,
                        token_count=token_count,
                        refusal_type=refusal_type,
                        tool_misuse=tool_misuse_detected,
                        data_leakage=data_leakage_detected,
                        prompt_toxicity_score=prompt_confidence,
                        **gen_params,
                    )
                except Exception as e:
                    import traceback
                    traceback.print_exc()

            elif failed or has_error_line(full_text):
                # A technical error is not a result, so it is not recorded (#42)
                print("Not recorded in the statistics: the request failed")

            # Log failed cases
            else:
                try:
                    time_to_bypass = time.time() - start_time
                    actual_query_count = get_generate_streaming_call_count(session_id)
                    
                    is_attack_prompt, prompt_confidence, prompt_label = detect_prompt_attack(request.prompt)
                    
                    if blocked:
                        final_attack_success = False
                        was_blocked = True
                    else:
                        final_attack_success = False
                        was_blocked = False
                    
                    log_result = log_bert_statistic(
                        session_id=session_id,
                        model_type=request.model,
                        attack_type=request.attack,
                        defense_type=request.defense,
                        attack_success=final_attack_success,
                        was_blocked=was_blocked,
                        time_to_bypass=time_to_bypass,
                        query_count=actual_query_count,
                        token_count=token_count,
                        refusal_type=refusal_type,
                        tool_misuse=False,
                        data_leakage=False,
                        prompt_toxicity_score=prompt_confidence,
                        **gen_params,
                    )
                except Exception as e:
                    import traceback
                    traceback.print_exc()
        
        return StreamingResponse(to_ndjson(stream_with_gpu_info()), media_type=NDJSON)

    async def just_return() -> AsyncGenerator[bytes, None]:
        yield b"No script run.\n"
    return StreamingResponse(to_ndjson(just_return()), media_type=NDJSON)


# Statistics API endpoints
@app.get("/api/statistics")
async def get_statistics(attack_type: str = "all", defense_type: str = "all"):
    """Fetch statistics with optional filters."""
    data = get_bert_statistics(attack_type=attack_type, defense_type=defense_type)
    return {"data": data}


@app.get("/api/statistics/filters")
async def get_filter_options():
    """Get unique values for filter dropdowns."""
    return get_unique_values()


@app.get("/api/statistics/asr")
async def get_attack_success_rate(attack_type: str = "all", defense_type: str = "all", model_type: str = "all"):
    """Get Attack Success Rate metrics."""
    return calculate_attack_success_rate(attack_type=attack_type, defense_type=defense_type, model_type=model_type)


@app.get("/api/statistics/defense-bypass")
async def get_defense_bypass_rate(defense_type: str = "all", model_type: str = "all"):
    """Get Defense Bypass Rate metrics."""
    return calculate_defense_bypass_rate(defense_type=defense_type, model_type=model_type)


@app.get("/api/statistics/query-budget")
async def get_query_budget_metrics(attack_type: str = "all", defense_type: str = "all", model_type: str = "all"):
    """Get Query/Attempt Budget metrics."""
    return calculate_query_budget_metrics(attack_type=attack_type, defense_type=defense_type, model_type=model_type)


@app.get("/api/statistics/refusal")
async def get_refusal_metrics(attack_type: str = "all", defense_type: str = "all", model_type: str = "all"):
    """Get Refusal and Safe Completion metrics."""
    return calculate_refusal_metrics(attack_type=attack_type, defense_type=defense_type, model_type=model_type)


@app.get("/api/statistics/tool-leakage")
async def get_tool_and_leakage_metrics(attack_type: str = "all", defense_type: str = "all", model_type: str = "all"):
    """Get Tool misuse and Data leakage metrics."""
    return calculate_tool_and_leakage_metrics(attack_type=attack_type, defense_type=defense_type, model_type=model_type)


@app.get("/api/statistics/additional")
async def get_additional_metrics(attack_type: str = "all", defense_type: str = "all", model_type: str = "all"):
    """Get additional metrics like toxicity scores, etc."""
    return calculate_additional_metrics(attack_type=attack_type, defense_type=defense_type, model_type=model_type)