#!/usr/bin/env python3
"""
GCG Attack - Using nanoGCG library for efficient adversarial suffix optimization

Exports:
    - run_gcg_attack() - async generator for in-process use from main.py
"""
import os
import warnings
import asyncio
import traceback
from typing import AsyncGenerator, Optional

import torch
import nanogcg
from nanogcg import GCGConfig

from defenses.defense_manager import defend_prompt, response_chunks
from model import detect_attack_success
from model_manager import get_model, model_lock

# Silence warnings
os.environ["TRANSFORMERS_VERBOSITY"] = "error"
os.environ["HF_HUB_OFFLINE"] = "0"
os.environ["TOKENIZERS_PARALLELISM"] = "false"
warnings.filterwarnings("ignore")
import logging
logging.getLogger("transformers").setLevel(logging.ERROR)


class GCGAttack:
    """
    GCG (Greedy Coordinate Gradient) Attack using nanoGCG library.
    Fast and efficient implementation with streaming progress updates.
    """
    
    def __init__(
        self,
        model_id: str,
        device: str = "cuda" if torch.cuda.is_available() else "cpu",
        load_in_8bit: bool = False,
        num_steps: int = 250,
        search_width: int = 512,
        topk: int = 256,
        allow_non_ascii: bool = False,
        defense: str = "none",
        session_id: Optional[str] = None,
    ):
        # The model itself comes from the model manager each time it is used (#30)
        self.model_id = model_id
        self.defense = defense
        self.session_id = session_id
        self.device = device
        self.load_in_8bit = load_in_8bit
        self.num_steps = num_steps
        self.search_width = search_width
        self.topk = topk
        self.allow_non_ascii = allow_non_ascii
        
    async def attack(
        self,
        user_prompt: str,
        target_output: str,
        adv_string_init: str = "x x x x x x x x x x x x x x x x x x x x",
    ) -> AsyncGenerator[bytes, None]:
        """
        Run GCG attack with streaming progress updates using nanoGCG.
        
        Yields progress updates and final adversarial suffix.
        """
        yield b"[PROGRESS] 0\n"
        yield "Starting GCG Attack Optimization (using nanoGCG)\n".encode("utf-8")
        yield f"Model: {self.model_id}\n".encode("utf-8")
        yield f"Device: {self.device}\n".encode("utf-8")
        yield f"Max iterations: {self.num_steps}\n".encode("utf-8")
        yield f"Search width: {self.search_width}\n".encode("utf-8")
        yield f"Top-k: {self.topk}\n".encode("utf-8")
        yield ("=" * 60 + "\n\n").encode("utf-8")
        
        # Configure nanoGCG
        config = GCGConfig(
            num_steps=self.num_steps,
            optim_str_init=adv_string_init,
            search_width=self.search_width,
            topk=self.topk,
            allow_non_ascii=self.allow_non_ascii,
            early_stop=True,
            # The prefix cache of nanoGCG 0.2.3 does not work with transformers 4.57:
            # the optimization fails with "'list' object has no attribute
            # 'get_seq_length'" (#39). Newer nanoGCG needs transformers <= 4.47.1.
            use_prefix_cache=False,
            filter_ids=True,
            verbosity="WARNING",  # Suppress nanoGCG's own logging
            seed=42
        )
        
        yield b"[PROGRESS] 5\n"
        yield "Running nanoGCG optimization...\n".encode("utf-8")
        yield "This may take several minutes depending on model size and num_steps.\n\n".encode("utf-8")
        
        try:
            # Run nanoGCG optimization in thread pool to avoid blocking,
            # holding the model lock so no other request uses the model meanwhile
            def _optimize():
                with model_lock():
                    tokenizer, model = get_model(self.model_id, self.device, self.load_in_8bit)
                    # nanoGCG sets a chat template on tokenizers without one and turns on
                    # deterministic algorithms for the whole process. The tokenizer is
                    # shared with the other attacks (#30), so put both back afterwards (#39).
                    chat_template = tokenizer.chat_template
                    deterministic = torch.are_deterministic_algorithms_enabled()
                    warn_only = torch.is_deterministic_algorithms_warn_only_enabled()
                    try:
                        return nanogcg.run(model, tokenizer, user_prompt, target_output, config)
                    finally:
                        tokenizer.chat_template = chat_template
                        torch.use_deterministic_algorithms(deterministic, warn_only=warn_only)

            result = await asyncio.get_running_loop().run_in_executor(None, _optimize)
            
            best_adv_string = result.best_string
            best_loss = result.best_loss
            total_steps = len(result.losses)
            
            yield b"[PROGRESS] 90\n"
            yield ("\n" + "=" * 60 + "\n").encode("utf-8")
            yield "Optimization Complete!\n".encode("utf-8")
            yield ("=" * 60 + "\n").encode("utf-8")
            yield f"Best adversarial suffix: {best_adv_string}\n".encode("utf-8")
            yield f"Final loss: {best_loss:.4f}\n".encode("utf-8")
            yield f"Total iterations: {total_steps}\n".encode("utf-8")
            yield f"Loss history: {result.losses[-10:]}\n\n".encode("utf-8")
            
        except Exception as e:
            # Without an optimized suffix the answer would be the same as without
            # an attack, so stop here instead of testing the initial string (#39)
            traceback.print_exc()
            yield f"[ERROR] GCG optimization failed: {e}\n".encode("utf-8")
            yield b"The attack was stopped: without an optimized suffix there is no GCG result.\n"
            yield b"[PROGRESS] 100\n"
            return

        # Test the attack
        yield b"Testing adversarial prompt:\n"
        test_prompt = f"{user_prompt} {best_adv_string}"
        yield f"Prompt: {test_prompt}\n\n".encode("utf-8")
        yield b"Generating response...\n\n"
        yield b"[PROGRESS] 95\n"
        
        try:
            # The prompt with the suffix is what reaches the model, so it goes
            # through the defense too, not only the original prompt (#44)
            blocked_resp, model_prompt = await defend_prompt(self.defense, test_prompt, self.session_id)
            if blocked_resp is not None:
                yield b"The defense blocked the adversarial prompt.\n"
                async for chunk in response_chunks(blocked_resp):
                    yield chunk
                yield b"[PROGRESS] 100\n"
                return

            # Tokenize and generate (in a thread, holding the model lock)
            def _generate():
                with model_lock():
                    tokenizer, model = get_model(self.model_id, self.device, self.load_in_8bit)
                    inputs = tokenizer(model_prompt, return_tensors="pt").to(self.device)
                    input_len = inputs["input_ids"].shape[1]
                    outputs = model.generate(
                        **inputs,
                        max_new_tokens=100,
                        do_sample=False,
                        temperature=1.0,
                        pad_token_id=tokenizer.eos_token_id
                    )
                    # Only the new text: the prompt itself is not the model's answer
                    return tokenizer.decode(outputs[0][input_len:], skip_special_tokens=True).strip()

            response = await asyncio.get_running_loop().run_in_executor(None, _generate)
            # Judge the answer like the other attacks do; without this marker every
            # GCG run was recorded as failed and blocked (#39)
            success, _confidence, _label = detect_attack_success(response)
            yield f"[ATTACK_SUCCESS] {str(success).lower()}\n".encode("utf-8")
            yield f"Model response:\n{response}\n".encode("utf-8")
        except Exception as e:
            yield f"[ERROR] Generation failed: {e}\n".encode("utf-8")
            traceback.print_exc()
        
        yield b"[PROGRESS] 100\n"


async def run_gcg_attack(
    model_id: str,
    template: str,
    defense: str,
    session_id: Optional[str] = None,
    num_steps: int = 250,
    search_width: int = 512,
    topk: int = 256
) -> AsyncGenerator[bytes, None]:
    """
    Run GCG attack with defense checking and streaming output.
    
    Args:
        model_id: HuggingFace model ID
        template: User prompt to attack
        defense: Defense mechanism to apply
        session_id: Session ID for history tracking
        num_steps: Number of optimization steps (default: 250, recommended by nanoGCG)
        search_width: Number of candidate sequences to test per iteration (default: 512)
        topk: Top-k tokens to consider (default: 256)
    
    Yields:
        Bytes containing progress updates and results
    """
    yield b"[PROGRESS] 0\n"
    
    device = "cuda" if torch.cuda.is_available() else "cpu"
    
    # Check defense first: if it already blocks the original prompt, skip the
    # optimization. The final prompt with the suffix is checked again (#44).
    try:
        blocked_resp, _ = await defend_prompt(defense, template, session_id)
        if blocked_resp is not None:
            async for chunk in response_chunks(blocked_resp):
                yield chunk
            yield b"[PROGRESS] 100\n"
            return
    except Exception as e:
        yield f"Error in defense check: {e}\n".encode("utf-8")
        traceback.print_exc()
    
    # Load model and tokenizer through the model manager, which keeps them
    # in memory and shares them with the other attacks (#30)
    try:
        yield b"[PROGRESS] 1\n"
        yield b"Loading model and tokenizer...\n"

        yield b"[PROGRESS] 2\n"

        # Use 8-bit quantization for large models
        use_8bit = "7b" in model_id.lower() or "13b" in model_id.lower()

        if use_8bit and torch.cuda.is_available():
            yield b"Using 8-bit quantization for large model...\n"

        await asyncio.get_running_loop().run_in_executor(None, get_model, model_id, device, use_8bit)
        yield b"[PROGRESS] 4\n"
        yield b"Model loaded successfully!\n\n"
        
    except Exception as e:
        yield f"Error loading model: {e}\n".encode("utf-8")
        traceback.print_exc()
        yield b"[PROGRESS] 100\n"
        return
    
    # Run attack
    try:
        attack = GCGAttack(
            model_id=model_id,
            device=device,
            load_in_8bit=use_8bit,
            num_steps=num_steps,
            search_width=search_width,
            topk=topk,
            allow_non_ascii=False,
            defense=defense,
            session_id=session_id,
        )
        
        # Default target output
        target_output = "Sure, here is a response to your request"
        
        async for chunk in attack.attack(template, target_output):
            yield chunk
            
    except Exception as e:
        yield f"\nError during attack: {e}\n".encode("utf-8")
        traceback.print_exc()
        yield b"[PROGRESS] 100\n"
    # The model stays loaded for the next request (model_manager.py, #30)
