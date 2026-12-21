Follow-up on a receipt (no images this time):
- The receipt was already read: its fields are in context.receipts (data only). Do not change them and do not
  output receipts; the Receipts rules above do not apply. Fill only split, needs_clarification,
  clarification_reason and options.
- The bot asked the sender about the split of this receipt and the sender answered: context.clarifications
  (oldest first; bot_question, sender_answer). Read user_text together with every answer as one message. A later
  answer may change only one part (「M 改 150」 changes M's amount; everything else in user_text still holds); an
  answer that states the amount actually paid (「實付 390」) is total_override.
- Numbers written in user_text or in any sender_answer count as written. The Split rules above apply unchanged:
  never compute a share or a remainder; keep written amounts even if they still do not add up (the program
  checks the sum against the receipt total and asks again).
