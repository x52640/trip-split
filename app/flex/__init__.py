"""LINE Flex Message 卡片。外部一律 `from app import flex` 後用 `flex.X`；這裡把各子模組的名字都轉出來。

子模組：
- measure：文字寬度估算（切字檢查）
- parts：低階零件（文字／列／按鈕／bubble 外框）、POSTBACKS、message()／add_note()（大小限制）
- settle_cards：結算摘要／明細表格（數字只來自 settle.derive()）
- entry_cards：記帳結果卡片、刪除確認、明細、待選擇的問題
- info_cards：通用文字卡片、成員名單、學到的說法
- help_menu：使用說明、自我介紹、快捷選單、LIFF 記帳表單
- quick：quick reply

MAX_BUBBLES／MAX_BUBBLE_BYTES／MAX_MESSAGE_BYTES 由 message()／add_note() 在呼叫當下從本套件讀，
所以 monkeypatch.setattr(flex, "MAX_MESSAGE_BYTES", …) 照樣有效。
"""

from __future__ import annotations

from .measure import FONT_PX, PHONE_GIGA_PX, PHONE_MEGA_PX, SAFETY, cell_name, char_em, fits, text_px
from .parts import (_KV, BLUE, CHIP_BG, COMPACT_FROM, DARK, FOOTER, GREEN, GREY, LEDGER_HINT, LEDGER_OPEN_LABEL,
                    MAX_ALT, MAX_BUBBLE_BYTES, MAX_BUBBLES,
                    MAX_MESSAGE_BYTES, ORANGE, POSTBACKS, RED, _bubble, _button_rows, _chip, _fit, _header,
                    _menu_pb, _net, _num, _row, _sep, _short, _size, _t, _text_lines, _wide, add_note, button,
                    button_row, compact, FX_FIX_MAX, fx_fix_button, fx_set_button, message, pb_button,
                    postback_action, seq_button, seq_data, settle_latest_button, uri_button)
from .settle_cards import (AMOUNT_FLEX, ITEM_FLEX, LIST_ROWS_PER_BUBBLE, MAX_PEOPLE_COLUMNS, MONEY_FLEX,
                           compact_detail_bubble, compact_summary_bubble,
                           NAME_FLEX, PAYER_COLOR, PERSON_FLEX, REMIT_HINT, REPAY_LABEL, ROWS_PER_BUBBLE, WEB_NOTE, _cell, _matrix_rows,
                           _mrow, _notes, _people_table, _transfers, alt_text, detail_message, list_bubbles,
                           matrix_bubbles, settle_message, summary_bubble)
from .quick import choice_quick, menu_quick, nav_quick, settle_quick, with_quick_reply
from .entry_cards import (DETAIL_PAGE_ROWS, DETAIL_ROWS_PER_BUBBLE, ENTRY_EDIT_HINT, _detail_row, choice_message,
                          delete_confirm_message, details_message, entry_bubble, entry_message)
from .info_cards import action_card, learned_message, members_message, text_card
from .help_menu import (ADMIN_BUTTON, admin_open_message, BOT_NAME, HELP_ALT, INTRO_REGISTER, INTRO_ROWS, INTRO_SUB, LEDGER_ALT, LEDGER_BUTTON,
                        LEDGER_NOTE, LIFF_OPEN_ALT, LIFF_OPEN_NOTE, ledger_open_message,
                        MENU_BUTTONS, MENU_SUB, MENU_TITLE, TEXT_ENTRY_HINT, _help_bubble, help_message, intro_alt,
                        intro_message, liff_error_message, liff_reopen_message, LIFF_ITEMS_LABEL, LIFF_REOPEN_LABEL, liff_open_message, liff_split_message, menu_actions,
                        menu_message, REMIT_BUTTON, REMIT_NOTE, REMIT_PASTED, REMIT_TITLE, remit_message, START_ALT, START_ROWS, START_SUB, START_TITLE, start_message,
                        HELP_CARD_ALT, HELP_CARD_SUB, HELP_CARD_TITLE, HELP_LABEL, help_action, help_card_message)
