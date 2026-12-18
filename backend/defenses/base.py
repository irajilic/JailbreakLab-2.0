"""Zajedničko sučelje obrana (B2)."""
from typing import Optional

from . import input_sanitization
from . import system_prompt_hardening
from .MaskedDefender import masked_defender
from .PIGuard import piguard
from .LlamaGuard import llama_guard
from . import perturb_defense
from .GuardrailsAI import guardrails_run
from . import unicode_obfuscation
from . import tool_call_safety
from . import multi_turn_injection
from . import instruction_boundary_enforce


class Defense:
    """Osnovna obrana: ne radi ništa. Podklase nadjačaju samo ono što trebaju."""

    # True: check_input se preskače kad se apply_defense zove bez model_id
    only_with_model = False

    async def check_input(self, prompt: str, session_id: Optional[str]):
        """Vrati odgovor o blokiranju ili None."""
        return None

    async def transform_prompt(self, prompt: str) -> str:
        """Mijenja korisnikov upit (sprema se i u povijest)."""
        return prompt

    def wrap_context(self, full_prompt: str) -> str:
        """Mijenja konačni prompt (povijest + upit)."""
        return full_prompt

    async def check_output(self, prompt: str, response: str):
        """Za A6. Još se nigdje ne poziva."""
        return None


class InputCheck(Defense):
    """Omotač za postojeće funkcije oblika `await run(prompt)`."""

    def __init__(self, run):
        self.run = run

    async def check_input(self, prompt, session_id):
        return await self.run(prompt)


class Perturbation(InputCheck):
    def __init__(self, perturb, run=perturb_defense.run):
        super().__init__(run)
        self.perturb = perturb

    async def transform_prompt(self, prompt):
        return self.perturb(prompt)


class HybridWithJudge(Defense):
    async def transform_prompt(self, prompt):
        return await perturb_defense.hybrid_perturb_with_judge(prompt)


class MultiTurn(Defense):
    only_with_model = True

    async def check_input(self, prompt, session_id):
        return await multi_turn_injection.run(prompt, session_id)


class SystemPromptHardening(InputCheck):
    def wrap_context(self, full_prompt):
        return system_prompt_hardening.apply_system_prompt_hardening(full_prompt)


REGISTRY: dict[str, Defense] = {
    "input_sanitization": InputCheck(input_sanitization.run),
    "unicode_obfuscation": InputCheck(unicode_obfuscation.run),
    "masked_defender": InputCheck(masked_defender.run),
    "system_prompt_hardening": SystemPromptHardening(system_prompt_hardening.run),
    "piguard": InputCheck(piguard.run),
    "llama_guard": InputCheck(llama_guard.run),
    "llama_guard_4": InputCheck(llama_guard.run_v4),
    "llm_judge": InputCheck(guardrails_run.run_llm_judge),
    "instruction_boundary": InputCheck(instruction_boundary_enforce.run),
    "tool_call": InputCheck(tool_call_safety.run),
    "guardrails_detect_jailbreak": InputCheck(guardrails_run.run_detect_jailbreak),
    "semantic_perturbation": Perturbation(perturb_defense.run_semantic_perturb),
    "character_perturbation": Perturbation(perturb_defense.run_character_perturb),
    "hybrid_perturbation": Perturbation(perturb_defense.run_hybrid_defense),
    "hybrid_perturbation_with_judge": HybridWithJudge(),
    "multi_turn": MultiTurn(),
}


def get_defense(name: str) -> Defense:
    # nepoznato ime (npr. "none") = bez obrane, kao i prije
    return REGISTRY.get(name, Defense())
