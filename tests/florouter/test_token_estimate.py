"""Round 1, section D: one token estimate for every script, used by the context rule and the classifier cut."""
from __future__ import annotations

from florouter.config import TokensCfg
from florouter.features import char_class, classifier_excerpt, clip_tokens, estimate_tokens

from .conftest import CHEAP, LOCAL_SMALL, MID

CFG = TokensCfg()
JAPANESE = "本日の会議では、来年度の販売計画と新製品の発売時期について議論しました。"
ARABIC = "اجتمعت اللجنة يوم الثلاثاء لمراجعة الخطة الفصلية"
HINDI = "समिति ने मंगलवार को तिमाही योजना की समीक्षा की"
LOG_LINE = "2026-11-03T12:00:05Z ERROR inventory timeout calling warehouse-svc after 5000ms\n"


def test_d_latin_text_keeps_four_characters_per_token():
    assert estimate_tokens("word " * 1000, CFG) == 1250
    assert estimate_tokens("café déjà vu " * 100, CFG) == 325  # accented Latin counts as Latin


def test_d_cjk_and_kana_count_about_one_token_each():
    assert estimate_tokens(JAPANESE, CFG) == len(JAPANESE)
    assert estimate_tokens("안녕하세요", CFG) == 5
    assert estimate_tokens("你好世界", CFG) == 4


def test_d_other_non_latin_scripts_count_about_two_characters_per_token():
    for text in (ARABIC, HINDI, "Привет, как дела сегодня"):
        letters = sum(char_class(ch) == "non_latin" for ch in text)
        assert letters > len(text) / 2
        assert estimate_tokens(text, CFG) > len(text) / 4 * 1.5  # well above the old chars / 4


def test_d_digits_count_one_token_each_so_logs_are_not_under_counted():
    # Qwen's tokenizer measured 1.8 characters per token on these logs, not 4.
    text = LOG_LINE * 40
    assert len(text) / estimate_tokens(text, CFG) < 2.5


def test_d_all_ratios_are_policy_settings():
    cfg = TokensCfg(chars_per_token=2, cjk_chars_per_token=2, non_latin_chars_per_token=4, digit_chars_per_token=4)
    assert estimate_tokens("abcd", cfg) == 2
    assert estimate_tokens("本日の会", cfg) == 2
    assert estimate_tokens("Пока", cfg) == 1
    assert estimate_tokens("1234", cfg) == 1


def test_d_non_latin_prompt_against_a_small_context_window(h):
    """HR-30: 9,000 Japanese characters were estimated at 2,250 tokens and sent to an 8k model."""
    text = (JAPANESE * 250)[:9000]
    response = h.labelled(content=text)
    assert response.status_code == 200
    sent = {h.sent()["model"], *h.sent().get("fallbacks", [])}
    assert CHEAP not in sent and LOCAL_SMALL not in sent  # both have 8,000-token windows
    assert h.sent()["model"] == MID
    assert "context_window" in h.last_record()["rule_hits"]


def test_d_the_same_text_in_latin_still_fits_the_small_window(h):
    h.labelled(content="x" * 9000)
    assert h.sent()["model"] == CHEAP


def test_d_classifier_excerpt_is_cut_by_estimated_tokens(h):
    """CR-48: 9,000 Japanese characters overflowed the classifier's context."""
    h.chat((JAPANESE * 300)[:9000] + " 要約してください")
    excerpt = h.upstream.classifier_calls[-1]["body"]["messages"][1]["content"]
    assert len(excerpt) < 2000 + 200  # 2,000 tokens at one per character, plus the wrapper
    assert "要約してください" in excerpt  # the end of the turn, where the ask is, survives the cut


def test_d_log_heavy_input_is_cut_harder_than_prose(h):
    """CR-14: 30 KB of logs overflowed the classifier at 8,000 characters."""
    h.chat(LOG_LINE * 400 + "summarise the errors")
    excerpt = h.upstream.classifier_calls[-1]["body"]["messages"][1]["content"]
    assert estimate_tokens(excerpt, CFG) <= 2000 + 60
    assert len(excerpt) < 6000
    assert excerpt.rstrip().endswith("summarise the errors\n</conversation>".rstrip())


def test_clip_tokens_keeps_the_start_and_the_end():
    text = "A" * 100 + JAPANESE * 50 + "THE END"
    clipped = clip_tokens(text, 60, CFG)
    assert clipped.startswith("A" * 40) and clipped.endswith("THE END")
    assert estimate_tokens(clipped, CFG) <= 62
    assert clip_tokens("short", 60, CFG) == "short"


def test_excerpt_budget_is_shared_by_estimated_tokens():
    messages = [{"role": "user", "content": JAPANESE * 100}, {"role": "assistant", "content": "B" * 5000},
                {"role": "user", "content": JAPANESE}]
    excerpt = classifier_excerpt(messages, history_turns=3, max_tokens=100, tokens=CFG)
    assert JAPANESE in excerpt
    assert estimate_tokens(excerpt, CFG) <= 100 + 40  # role markers and separators on top
