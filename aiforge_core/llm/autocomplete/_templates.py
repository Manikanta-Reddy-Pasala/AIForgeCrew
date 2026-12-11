"""Fill-in-the-middle prompt templates, picked by model name.

A code model trained for FIM completes ``prefix <hole> suffix`` far better than
a chat model asked to "return only the missing code": it never explains, never
fences, never repeats the line it was given. Each family spells the hole with
its own special tokens, so the template must match the model — the wrong one
makes the model write the tokens out as text.

Selection (``AIFORGE_AUTOCOMPLETE_FIM``):

* ``auto`` (default) — by model name (:func:`template_for_name`); a name that
  names no family is probed once with the Qwen template (the commonest local
  coder) and remembered per endpoint+model (see ``_engine``);
* a template name (``qwen`` / ``deepseek`` / ``codellama`` / ``starcoder`` /
  ``codestral``) — always that one;
* ``chat`` or ``off`` — never FIM, always the chat fallback;
* ``model=template`` pairs, ``;`` or ``,`` separated (``q38-coder=qwen;os-fast=chat``)
  — per model, ``auto`` for the rest. A served alias rarely carries its
  family in its name, so this is how an operator names it.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field


@dataclass(frozen=True)
class FimTemplate:
    name: str
    fmt: str                       # {prefix} {suffix} placeholders
    stop: "tuple[str, ...]" = field(default_factory=tuple)
    #: Repo-level context: how one extra file is written in front of the hole
    #: ({path} {text}); empty = the family has no such format, context dropped.
    file_fmt: str = ""

    def render(self, prefix: str, suffix: str,
               files: "list[tuple[str, str]] | None" = None) -> str:
        head = ""
        if files and self.file_fmt:
            head = "".join(self.file_fmt.format(path=p, text=t) for p, t in files)
        return head + self.fmt.format(prefix=prefix, suffix=suffix)


TEMPLATES: "dict[str, FimTemplate]" = {
    "qwen": FimTemplate(
        "qwen", "<|fim_prefix|>{prefix}<|fim_suffix|>{suffix}<|fim_middle|>",
        ("<|endoftext|>", "<|file_sep|>", "<|fim_prefix|>", "<|fim_suffix|>",
         "<|fim_middle|>", "<|fim_pad|>", "<|repo_name|>", "<|im_end|>"),
        "<|file_sep|>{path}\n{text}\n"),
    "deepseek": FimTemplate(
        "deepseek", "<｜fim▁begin｜>{prefix}<｜fim▁hole｜>{suffix}<｜fim▁end｜>",
        ("<|EOT|>", "<｜end▁of▁sentence｜>", "<｜fim▁begin｜>", "<｜fim▁hole｜>",
         "<｜fim▁end｜>")),
    "codellama": FimTemplate(
        "codellama", "<PRE> {prefix} <SUF>{suffix} <MID>",
        ("<EOT>", "<PRE>", "<SUF>", "<MID>", "</s>")),
    "starcoder": FimTemplate(
        "starcoder", "<fim_prefix>{prefix}<fim_suffix>{suffix}<fim_middle>",
        ("<|endoftext|>", "<file_sep>", "<fim_prefix>", "<fim_suffix>",
         "<fim_middle>"),
        "<file_sep>{path}\n{text}\n"),
    "codestral": FimTemplate(
        "codestral", "[SUFFIX]{suffix}[PREFIX]{prefix}",
        ("</s>", "[SUFFIX]", "[PREFIX]", "[INST]", "[/INST]")),
}

#: Name markers → template, checked in order (first hit wins). Lower-cased
#: substring match on the model id, so ``Qwen2.5-Coder-7B-Instruct-4bit`` and
#: ``qwen3-coder:30b`` both land on qwen.
_NAME_MARKERS: "tuple[tuple[str, str], ...]" = (
    ("deepseek", "deepseek"),
    ("codellama", "codellama"),
    ("code-llama", "codellama"),
    ("codestral", "codestral"),
    ("starcoder", "starcoder"),
    ("santacoder", "starcoder"),
    ("stable-code", "starcoder"),
    ("granite", "starcoder"),
    ("qwen", "qwen"),
)

#: Answers of :func:`choose` besides a template.
CHAT = "chat"
PROBE = "probe"


def template_for_name(model: str) -> "FimTemplate | None":
    m = (model or "").lower()
    for marker, name in _NAME_MARKERS:
        if marker in m:
            return TEMPLATES[name]
    return None


def _setting() -> str:
    return (os.environ.get("AIFORGE_AUTOCOMPLETE_FIM") or "auto").strip()


def _per_model(raw: str) -> "dict[str, str]":
    out: dict[str, str] = {}
    for part in raw.replace(";", ",").split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            if k.strip():
                out[k.strip().lower()] = v.strip().lower()
    return out


def choose(model: str, setting: "str | None" = None) -> "FimTemplate | str":
    """The template for ``model``, or :data:`CHAT` (no FIM), or :data:`PROBE`
    (auto mode and the name says nothing: try FIM once and see)."""
    raw = _setting() if setting is None else setting
    pick = raw.lower()
    if "=" in raw:
        pick = _per_model(raw).get((model or "").lower(), "auto")
    if pick in ("chat", "off", "none", "0", "false"):
        return CHAT
    if pick in TEMPLATES:
        return TEMPLATES[pick]
    named = template_for_name(model)
    return named if named is not None else PROBE


__all__ = ["CHAT", "PROBE", "TEMPLATES", "FimTemplate", "choose", "template_for_name"]
