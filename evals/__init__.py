"""Phase 6 (#334): scoring the paper trades. Laptop only, over a COPY of the journal.

Rules for everything in evals/ (#334 section 7; tests/test_evals_boundary.py checks them):
  - it reads a journal copy and its decision records, passed as --journal / --records. It
    never reads the live journal under this repo's journal/, never takes the journal's lock,
    and never writes under journal/;
  - it imports nothing that can place, change or approve an order, run a decision or call
    Claude: not tools.broker, pipeline.send, pipeline.orders, pipeline.order_flow,
    pipeline.decide, pipeline.run_day, agents or anthropic, directly or through another
    project module. journal.orders is used for its pure replay only;
  - money is Decimal, from the journal's recorded values and the tools. No model is involved,
    and nothing here feeds a decision, an approval or a limit;
  - no billed call. Market data (a later PR) is Alpaca's flat-fee bars only, run by Ivan.
"""
