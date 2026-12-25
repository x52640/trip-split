"""指令分派、權限、成員名單（SPEC §7）。

run() 在 worker 執行緒中同步執行：不需 LLM 的指令直接完成（含事件結束），
需要 LLM 的記帳回傳 EntryPlan 交給 worker 保留名額後處理。

拆成子模組；這裡重新匯出全部名稱，外部照舊用 commands.X／from app.commands import X
（monkeypatch.setattr(commands, "run", …) 也照舊生效：worker／intent 都是查 commands.run）。
"""

from __future__ import annotations

from .common import (  # noqa: F401
    EDIT_RE, FX_CMD_RE, FX_IMAGE_RE, FX_SUB_RE, MAX_ALT_TEXT,
    REMIT_RE, REPAY_RE, SETTLE_RE, _is_admin, _sender_ok, dataclasses_replace,
    combine, entry_card, flex_nav, help_text, write,
)
from .help_menu import (  # noqa: F401
    INTRO_WORDS, MENU_TEXT, MENU_WORDS, _TRAIL_PUNCT, card_check_reply, demo_reply,
    help_reply, intro_for, intro_reply, is_menu, ledger_reply, liff_open_reply, liff_split_reply, menu_reply,
    remit_reply, start_reply,
)
from .liff_form import (  # noqa: F401
    _liff_error, liff_edit, liff_entry,
)
from .members import (  # noqa: F401
    ADD_MEMBER_WORDS, NAME_BAD_CHARS, RESERVED_NAMES, ROSTER_GATE, _bad_nickname, _members, _name_owner,
    add_guide, add_guide_view, confirm_roster, fix_roster, list_members, register, roster_action, roster_gate,
    set_active, welcome, welcome_register, welcome_view, with_action, JOIN_LABEL, auto_confirm, confirmed_line,
    confirmed_reply, join_action_pair, join_web_action, WEB_NOTE,
)
from .onboarding import (  # noqa: F401
    JOIN_WORDS, already_joined, chat_nudge, join_card, join_gate, join_press, join_view, nudge, with_nudge,
)
from .liff_join import (  # noqa: F401
    join_data, liff_join, suggest_nickname,
)
from .liff_family import (  # noqa: F401
    family_data, liff_family_add, liff_family_edit, liff_family_readd,
)
from .liff_items import (  # noqa: F401
    liff_items,
)
from .liff_repay import (  # noqa: F401
    liff_repay, page_data,
)
from .liff_setup import (  # noqa: F401
    liff_setup, setup_data,
)
from .views import (  # noqa: F401
    details, query_view,
)
from .expenses import (  # noqa: F401
    EDIT_FORMAT, QUOTE_FORMS, _QAMT, _QCUR, _QSET,
    _QV, _editable, confirm_expense, confirm_seq, delete_ask,
    ambiguous_reply, delete_expense, delete_seq, edit_expense, form_only_card, quote_form, quoted_receipt_card, run_quote,
)
from .settle_fx import (  # noqa: F401
    MAX_MENTION_LINES, NO_FX_NOTE, SETTLE_DETAIL, SETTLE_ORIG, SETTLE_TWD, _USER_ID, base_currency, choose_rate,
    choose_rates, confirm_receipt, fx_items, fx_quotes_cmd, live_rate_source, live_source, needs_live, pending_receipt,
    receipt_reply, set_fx, set_fx_button, settle, settle_prefix, settle_words, target_code, transfer_mentions,
)
from .repayment import (  # noqa: F401
    REPAY_ARGS, REPAY_FORMAT, _CUR, record_repay, repay,
    repay_forbidden,
)
from .aliases import (  # noqa: F401
    ALIAS_CURRENCY, ALIAS_FORBIDDEN, ALIAS_FORMAT, MAX_ALIASES, _ALIAS_CHANGE_WORDS,
    _QUOTES, _SEP, _STRIP, _alias_args, _alias_other,
    _alias_target, _bad_alias, _save_aliases, alias_cmd,
)
from .natural import (  # noqa: F401
    ALIAS_LIST_ASK, _ALIAS_ASK, _ALIAS_FILLER, _ALIAS_LEAD, _ALIAS_NL,
    _CJK, _NAME_TOKEN, _NL_NAME_CHARS, _OTHER_CMD, _RATE,
    _canonical_alias, _natural_name, canonical, defers, defers_to_llm,
)
from .command_lines import (  # noqa: F401
    COMMAND_FORMATS, READ_ONLY, _low_risk, command_card, inline,
    llm_commands, run_lines,
)
from .choice_resolve import (  # noqa: F401
    _resolve_multi, _resolve_repay, resolve_choice, typed_choice,
)
from .learned import (  # noqa: F401
    forget_learned, learned_list, options_card, reject_learned,
)
from .router import (  # noqa: F401
    DETAIL_ARGS, FxImagePlan, FxQuotePlan, HELP_WORDS, LEARNED_WORDS, POSTBACK_COMMANDS,
    RERUN_POSTBACKS, SEQ_POSTBACKS, SETUP_WORDS, SettlePlan, SettleTwdPlan, free_text,
    run, run_postback,
)
