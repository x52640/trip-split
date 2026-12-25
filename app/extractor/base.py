"""Extractor 介面、輸出 schema 與驗證、收據驗算（SPEC §8.2、§8.3、§11）。

LLM 只負責讀取；這裡把輸出驗成固定型別，任何不合法 → ExtractorError("schema")，不入帳。

實作分在同目錄的子模組；這裡只轉出名字，`from app.extractor.base import X` 照舊可用：
- models：ExtractorError、MemberRef、CommandConstraints、Receipt、ExtractionResult、TextItem、TextIntent、Extractor
- schemas：JSON schema 與常數
- parse：parse_result、parse_text_intent、blank_intent、resolved_intent
- fx：換匯收據（FX_SCHEMA、FxReceipt、parse_fx_result）
- items：收據品項（逐項分帳；直接 import 子模組，這裡不轉出）
- checks：arithmetic_check
"""

from __future__ import annotations

from .checks import arithmetic_check
from .fx import _DIGITS, FX_DIRECTIONS, FX_SCHEMA, FxReceipt, parse_fx_result
from .models import (CommandConstraints, ExtractionResult, Extractor, ExtractorError, MemberRef,
                     Receipt, TextIntent, TextItem)
from .parse import (_bad, _commands, _currency_code, _keys, _line_items, _opt_amount, _opt_text, _options,
                    _query_fields, _receipt, _text_items, ALSO, blank_intent, drop_internal, parse_result,
                    parse_text_intent, resolved_intent)
from .schemas import (_DATE, _DATE_SCOPE, _TEXT_CAP, AMOUNT_RE, CATEGORIES, COMMAND_NAMES, CONFIDENCES, INTENTS,
                      MAX_COMMANDS, MAX_LINE_ITEMS, MAX_NEW_PEOPLE, MAX_OPTIONS, MAX_TEXT_ITEMS, TEMP_KEY_RE, OPTIONAL_TEXT_KEYS,
                      POSITIVE_AMOUNT_RE, QUERY_VIEWS, RECEIPT_SCHEMA, RESOLVED_INTENTS, RESOLVED_KEYS,
                      RESOLVED_SCHEMA, RESULT_SCHEMA, TEXT_SCHEMA, _nullable_amount)
