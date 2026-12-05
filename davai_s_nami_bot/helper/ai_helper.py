import logging
import re

from .ai.perplexity_helper import PerplexityHelper
from .ai.open_ai_helper import OpenAIHelper
from .ai.claude_helper import ClaudeHelper
from .ai.gemini_helper import GeminiHelper
from .ai.openai_models import chat_kwargs, create_chat_completion
from .ai.prompts import record_prompt_call

from .dsn_parameters import DSNParameters
from ..scoring import merge_editorial_result

log = logging.getLogger(__name__)

_CLICHE_PATTERN = re.compile(
    r"уникальн\w*|невероятн\w*|незабываем\w*|восхитительн\w*|потрясающ\w*",
    re.IGNORECASE,
)
_IMPERATIVE_PATTERN = re.compile(
    r"\bприготовьт\w*|\bприходи\w*|\bне пропусти\w*|\bпосети\w*|\bузнай\w*",
    re.IGNORECASE,
)


def lint_prepared_text(text: str) -> list[str]:
    """Return a list of violated-rule descriptions, or [] if text is clean."""
    if not text:
        return []
    issues = []
    cliches = set(m.group(0).lower() for m in _CLICHE_PATTERN.finditer(text))
    if cliches:
        issues.append(f"ad clichés: {sorted(cliches)}")
    imperatives = set(m.group(0).lower() for m in _IMPERATIVE_PATTERN.finditer(text))
    if imperatives:
        issues.append(f"imperative mood: {sorted(imperatives)}")
    return issues


class AIHelper:
    def __init__(self, model_name: str = None, task: str = None):
        """``task`` (channel / api / digest) picks ``ai_model_<task>`` and
        ``<provider>_model_<task>`` params when set, else the shared ones."""
        dsn_param = DSNParameters()
        self.perplexity_helper = PerplexityHelper(dsn_param, task)
        self.openai_helper = OpenAIHelper(dsn_param, task)
        self.claude_helper = ClaudeHelper(dsn_param, task)
        self.gemini_helper = GeminiHelper(dsn_param, task)

        # Model in priority
        self.models = [
            ('gemini', self.gemini_helper),
            ('openai', self.openai_helper),
            ('claude', self.claude_helper),
            ('perplexity', self.perplexity_helper),
        ]

        self.current_model_index = 0
        self.current_model = self.models[self.current_model_index][1]

        provider = model_name or dsn_param.task_parameter('ai_model', task)
        if provider:
            self.set_model_by_name(provider)

    def set_model_by_name(self, model_name: str):
        """Set current model by name (unknown name → first provider, with a log)."""
        model_name = (model_name or '').strip().lower()
        for i, (name, model) in enumerate(self.models):
            if name == model_name:
                self.current_model_index = i
                self.current_model = model
                log.info(f"AIHelper: provider set to {name}")
                return

        log.warning(
            f"AIHelper: unknown provider {model_name!r}, falling back to "
            f"{self.models[0][0]}. Known: {[name for name, _ in self.models]}"
        )
        self.current_model_index = 0
        self.current_model = self.models[0][1]


    def switch_to_next_model(self):
        """Switch on next model in list"""
        self.current_model_index = (self.current_model_index + 1) % len(self.models)
        model_name, model = self.models[self.current_model_index]
        self.current_model = model
        print(f"Switched on model: {model_name}")

    # def ai_balance(self):
    #     return self.perplexity_helper.ai_balance() + self.openai_helper.ai_balance() + self.claude_helper.ai_balance() + self.gemini_helper.ai_balance()

    def refactor_post(self, event):
        return self.current_model.refactor_post(event)

    def parse_ai_answer(self):
        return self.current_model.parse_ai_answer()
    
    def new_event_data(self, event):
        self.current_model.answer = None
        ai_event = self.current_model.new_event_data(event)
        issues = lint_prepared_text(ai_event.get('prepared_text'))
        if issues:
            model_name = self.models[self.current_model_index][0]
            log.warning(
                f"new_event_data: prepared_text for event_id={event.get('event_id')} "
                f"(model={model_name}) violates prompt rules: {issues}"
            )
        return merge_editorial_result(event, ai_event)

    def generate_text(
        self, system_prompt: str, user_prompt: str, temperature: float = 0.7,
        max_tokens: int = 2000, require_complete: bool = False,
    ) -> str:
        """Universal text generation using the current model.

        Works with any provider (Claude, OpenAI, Gemini, Perplexity).
        Returns the raw text response.
        """
        model = self.current_model
        model_name = self.models[self.current_model_index][0]
        log.info(f"generate_text: using provider={model_name}")

        if isinstance(model, PerplexityHelper):
            return model.generate_text(
                system_prompt, user_prompt,
                max_tokens=max_tokens, require_complete=require_complete,
            )
        if isinstance(model, ClaudeHelper):
            messages = [{"role": "user", "content": user_prompt}]
            message = model.client.messages.create(
                model=model.claude_model,
                max_tokens=max_tokens,
                system=system_prompt,
                messages=messages,
            )
            record_prompt_call(
                "text_generation", model.claude_model,
                [{"role": "system", "content": system_prompt}, *messages],
                getattr(message, "model", None),
            )
            log.info(f"generate_text: Claude stop_reason={message.stop_reason}, "
                     f"usage=in:{message.usage.input_tokens}/out:{message.usage.output_tokens}")
            if message.stop_reason not in ('end_turn', 'stop_sequence', None):
                log.warning("generate_text: incomplete response (stop_reason=%s)", message.stop_reason)
                if require_complete:
                    raise ValueError(f"incomplete AI response: {message.stop_reason}")
            return message.content[0].text
        else:
            # OpenAI-compatible: OpenAI and Gemini
            model_id = getattr(model, 'model', None) or getattr(model, 'openai_model', None)
            completion = create_chat_completion(
                model.client,
                model_id,
                [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                **chat_kwargs(
                    model_id,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    reasoning_effort=getattr(model, 'reasoning_effort', None),
                ),
            )
            finish_reason = completion.choices[0].finish_reason
            usage = getattr(completion, 'usage', None)
            log.info(
                "generate_text: provider=%s model=%s finish_reason=%s tokens_in=%s tokens_out=%s",
                model_name, model_id, finish_reason,
                getattr(usage, 'prompt_tokens', None), getattr(usage, 'completion_tokens', None),
            )
            if finish_reason not in ('stop', None):
                log.warning("generate_text: incomplete response (finish_reason=%s)", finish_reason)
                if require_complete:
                    raise ValueError(f"incomplete AI response: {finish_reason}")
            return completion.choices[0].message.content
