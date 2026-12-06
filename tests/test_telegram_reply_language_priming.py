"""The Telegram agent must not be primed toward Portuguese.

An English-only chat once got Portuguese replies from the first turn; the
skill and safety-net prompt carried Portuguese example strings and a
"Portuguese if they wrote in PT" hint. Multi-language support is an explicit
rule, not something inferred from examples.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FILES = [ROOT / "skills/aw-agent-telegram/SKILL.md", ROOT / "prompts/telegram.md"]
PT_ACCENTS = re.compile(r"[áéíóúãõçâêô]", re.I)
PT_WORDS = re.compile(r"\b(agora|aguardando|proxima|manda|voltando|fazendo|vou te|atualizando)\b", re.I)


def test_no_portuguese_examples_or_hints():
    for f in FILES:
        text = f.read_text(encoding="utf-8")
        assert not PT_ACCENTS.search(text), f
        assert not PT_WORDS.search(text), f
        assert "Portuguese" not in text, f


def test_reply_language_rule_present():
    skill = FILES[0].read_text(encoding="utf-8")
    assert "## Reply language" in skill
    assert "latest" in skill and "English" in skill


def test_both_sources_state_the_operative_rule():
    for f in FILES:
        text = f.read_text(encoding="utf-8")
        assert re.search(r"latest\W*\s+message", text), f
        assert re.search(r"(default to|use)\s+English", text), f
