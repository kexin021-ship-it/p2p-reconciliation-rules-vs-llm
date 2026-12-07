"""Free-form LLM agent for October month-end P2P reconciliation (OpenAI API, tool calling).

Unlike llm.py (fixed workflow: code hands the LLM one PO's records at a time and the prompt
prescribes the worksheet steps), here the LLM gets only the task and four tools. It decides by itself which tables to
read, which POs to look at, which records to follow, and when it is done.

Usage (in the project folder's terminal):
  python agent.py                  # one run  -> results/agent_findings_v8_run<N>.csv
  python agent.py --runs 2         # two runs in a row (run numbers continue from what already exists)
  python agent.py --test --runs 3  # held-out test set -> results/test_agent_findings_v8_run<N>.csv (prompt unchanged)
  python evaluate.py --runs results/agent_findings_v8          # summary across all runs
  python evaluate.py results/agent_findings_v8_run1.csv        # one run in detail
Every tool call the agent makes is saved to results/llm_raw_v8/agent_trace_run<N>.json.

v2 changes (2026-11-12, decided on the 10-PO dev set):
  1. explanation is written BEFORE cause_category / problem_key
  2. new tool get_po_records: returns all records linked to one PO, unprocessed
     (no totals, no comparisons) - the agent decides when to use it and does the maths itself
  3. one difference = one finding, on the record that caused it (shared rule text)
  4. every cause must cite a supporting record, otherwise insufficient_evidence (shared rule text)

v4 (2026-11-12): new shared category definitions + decision rules from llm.py (no v3 for the agent;
the workflow's v3 change was its worksheet only). Version numbers aligned so v4 = same definitions.

v5 (2026-11-12, agent only; workflow stays v4): deliverable standard "the difference must reconcile".
  v4 omitted the pure-timing POs (P00001, P00002) in 3/3 runs. Now: every PO with an October difference
  needs a finding (timing included); each finding states the amount of the difference it explains; before
  submitting, the agent checks these add up to total October bills minus total October receipts.

v6 (2026-11-12, agent only): v5 agents never ran the check (totals 700 / -5,600 / -100 vs 900) and submitted anyway.
  Now the check is enforced, but the agent still computes every figure itself:
  (1) the agent must compute and submit total October bills, total October receipts and the difference;
  (2) submit_findings acts as a grader that says WHAT is wrong but never gives the correct figure:
      - "your October bill (or receipt) total is wrong, recompute it"
      - "your findings add up to X, your own total difference is Y, gap Y-X" (both the agent's own numbers)
  (3) stop after MAX_BOUNCES (5) rejected submissions without returning findings.

v7 (2026-11-12): only the shared category list changed (new vendor_underbilled, from llm.py v5).
  Same review (before any v7 run): shared month-end cut-off rules (from llm.py) and the same sampling settings
  as the workflow: reasoning_effort="none", temperature=0.
  Also new tool `calculate` (user's choice): the agent decides which figures to use and how to combine them;
  the tool only does the arithmetic (+ - * / and brackets). Reason: in agent v6 its own October totals were
  wrong in 18/18 submissions, and every rejection costs another model call.

v8 (2026-11-13): only the shared definition text changed (llm.py v6: underbilled vs unrecorded_return;
  "Month-end position" section name; arrived-in-October-recorded-later -> cut_off_error rule).

Needs:  pip install openai   and the OPENAI_API_KEY environment variable.
"""
import ast, csv, json, operator, os, sys
from decimal import Decimal
from reconciliation_totals import format_totals, period_totals

# Always work inside this script's own folder, wherever it is run from
os.chdir(os.path.dirname(os.path.abspath(__file__)))

# Same data, model, period and category definitions as the fixed workflow
from llm import (load, build_cases, CATEGORIES, CATEGORY_TEXT, MODEL, REASONING_EFFORT, TEMPERATURE,
                 DATA_ZIP, TEST_DATA_ZIP, PERIOD, RUN_DATE, RESULTS_DIR,
                 runs_requested, next_run_number, write_findings)

RAW_DIR = "llm_raw_v8"   # agent v8 = v7 (calculator, cut-off, temperature 0) + llm.py v6 definition fixes

OUT_PREFIX = "agent_findings_v8"   # + _run<N>.csv
MAX_BOUNCES = 5      # stop the run after this many rejected submissions
MAX_STEPS = 60          # safety stop: max number of model turns
MAX_ROWS = 200          # max rows returned by one query

SYSTEM_PROMPT = f"""You are an accounts payable analyst doing the {PERIOD} month-end reconciliation
in an Odoo database. Today is {RUN_DATE}.

Goal: the {PERIOD} receipt value (stock moves done in {PERIOD}) does not equal the {PERIOD}
vendor bill value (bills with invoice_date in {PERIOD}). Find every record that explains
the difference, or that is otherwise wrong, across ALL purchase orders, and say why.

You can only see the data through the tools. Investigate however you think best, then call
submit_findings exactly once with all your findings. Nothing else you write is kept.

How Odoo records link together:
- purchase_order_line.order_id -> purchase_order.id
- stock_move.purchase_line_id -> purchase_order_line.id ; stock_move.picking_id -> stock_picking.id
- stock_picking.origin holds the PO name; a return has return_of_picking_id set
- account_move_line.move_id -> account_move.id (the bill) ; account_move_line.purchase_line_id -> purchase_order_line.id
- account_move.invoice_origin holds the PO name
- product_supplierinfo holds agreed vendor prices (partner_id + product_id)
- mail_message holds chatter notes; a note belongs to the record identified by model + res_id
  (model purchase.order / stock.picking / account.move, res_id = that table's id)

Each finding needs the PO name in "po".

Deliverable standard - the difference must reconcile:
- Every PO with a non-zero {PERIOD} difference ({PERIOD} bill value minus {PERIOD} receipt value)
  needs at least one finding, including pure timing differences.
- Give each finding explained_difference: the part of the {PERIOD} difference (bill minus receipt)
  it explains; negative when receipts exceed bills; 0 if it explains none.
- Use the authoritative period totals in the task message. Investigate the POs and explain the difference.
- Use the calculate tool for arithmetic on individual findings. Your explained_difference values must
  add up to the authoritative period difference.
- submit_findings checks the evidence and the sum of your findings. If rejected, investigate further
  and submit the COMPLETE corrected list again.

""" + CATEGORY_TEXT

SYSTEM_PROMPT += "\nEvidence for submit_findings:\n- Use problem_key to locate the business issue. Use evidence_keys for the monetary calculation.\n- For a receipt or return, cite stock.move:<id> using the stock_move_id from get_po_records. Check the stock_move date in query_table when the period is unclear. For a bill line, cite account.move.line:<id> using account_move_line_id and check its parent bill's invoice_date.\n- Include each in-period line used for the finding once. Use an empty evidence_keys list only when explained_difference is zero and there are no amount lines to cite. Compute explained_difference as bill line subtotals minus signed stock move values. Leave out prior- or later-period lines from the arithmetic even when they explain a timing difference.\n- If submission feedback identifies a wrong key or difference, recheck the source rows and recalculate before resubmitting the complete list.\n"

SYSTEM_PROMPT += """
Before submitting, check coverage PO by PO:
- Build your PO list from both in-period bills and in-period stock moves. Include bill-only and receipt-only POs. Retrieve any omitted rows when a query returns fewer rows than its row_count.
- For each PO, check the in-period bill lines and signed stock moves, including returns. Use calculate to compare their subtotals and classify the PO as balanced, explained, or cause unresolved.
- Check that every nonzero PO difference is represented in findings and that the findings for each such PO add up to its difference. If the cause is unresolved, report what the records establish and what still needs checking. Avoid counting the same amount twice.
- If the batch still has an unexplained net amount, recheck omitted POs, incomplete record sets, cross-period entries, and return signs before resubmitting.
"""

TOOLS = [
    {"type": "function", "function": {
        "name": "list_tables",
        "description": "List all tables with their column names and row counts.",
        "parameters": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
        "strict": True}},
    {"type": "function", "function": {
        "name": "query_table",
        "description": "Return rows of one table that match ALL filters (empty filters = all rows). "
                       "op 'eq' = exact match, 'contains' = substring, 'startswith' = prefix (e.g. a month '2026-10').",
        "parameters": {"type": "object", "properties": {
            "table": {"type": "string"},
            "filters": {"type": "array", "items": {"type": "object", "properties": {
                "column": {"type": "string"},
                "op": {"type": "string", "enum": ["eq", "contains", "startswith"]},
                "value": {"type": "string"}},
                "required": ["column", "op", "value"], "additionalProperties": False}}},
            "required": ["table", "filters"], "additionalProperties": False},
        "strict": True}},
    {"type": "function", "function": {
        "name": "get_po_records",
        "description": "Return every record linked to one purchase order, exactly as stored: the PO, "
                       "its lines with agreed vendor prices, all receipts and returns with their stock moves, "
                       "all vendor bills with their lines, and the chatter notes on each of those records. "
                       "Nothing is added up or compared for you.",
        "parameters": {"type": "object", "properties": {"po": {"type": "string", "description": "PO name, e.g. P00001"}},
                       "required": ["po"], "additionalProperties": False},
        "strict": True}},
    {"type": "function", "function": {
        "name": "calculate",
        "description": "Evaluate an arithmetic expression and return the exact result. "
                       "Supports numbers, + - * / and brackets, e.g. '3000 + 1700 - 250' or '(33 - 30) * 30'.",
        "parameters": {"type": "object", "properties": {"expression": {"type": "string"}},
                       "required": ["expression"], "additionalProperties": False},
        "strict": True}},
    {"type": "function", "function": {
        "name": "submit_findings",
        "description": "Submit the final list of findings. Call once, at the end.",
        "parameters": {"type": "object", "properties": {"findings": {"type": "array", "items": {
            "type": "object", "properties": {
                "po": {"type": "string"},
                "explanation": {"type": "string"},
                "cause_category": {"type": "string", "enum": CATEGORIES},
                "problem_key": {"type": "string"},
                "evidence_keys": {"type": "array", "items": {"type": "string"},
                                  "description": "Distinct in-period stock.move:<id> and account.move.line:<id> keys used to compute this finding as bills minus receipts. Use only records contributing to this finding."},
                "explained_difference": {"type": "number"},
                "action": {"type": "string"}},
            "required": ["po", "explanation", "cause_category", "problem_key", "evidence_keys", "explained_difference", "action"],
            "additionalProperties": False}}},
            "required": ["findings"],
            "additionalProperties": False},
        "strict": True}},
]


_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
        ast.USub: operator.neg, ast.UAdd: operator.pos}


def calculate(expression):
    """Safe arithmetic: numbers, + - * / and brackets only (no names, no function calls)."""
    def ev(node):
        if isinstance(node, ast.Expression):
            return ev(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            return node.value
        if isinstance(node, ast.BinOp) and type(node.op) in _OPS:
            return _OPS[type(node.op)](ev(node.left), ev(node.right))
        if isinstance(node, ast.UnaryOp) and type(node.op) in _OPS:
            return _OPS[type(node.op)](ev(node.operand))
        raise ValueError("only numbers, + - * / and brackets are allowed")
    try:
        result = ev(ast.parse(expression.replace(",", ""), mode="eval"))
        return {"expression": expression, "result": round(result, 6)}
    except Exception as e:
        return {"expression": expression, "error": str(e)}


def run_tool(tables, cases, name, args):
    if name == "calculate":
        return calculate(args["expression"])
    if name == "get_po_records":
        if args["po"] not in cases:
            return {"error": f"unknown PO {args['po']}", "known_pos": list(cases)}
        return cases[args["po"]]
    if name == "list_tables":
        return {t: {"columns": list(rows[0].keys()) if rows else [], "rows": len(rows)}
                for t, rows in tables.items()}
    if name == "query_table":
        if args["table"] not in tables:
            return {"error": f"unknown table {args['table']}", "tables": list(tables)}
        rows = tables[args["table"]]
        for f in args["filters"]:
            col, op, val = f["column"], f["op"], f["value"]
            if rows and col not in rows[0]:
                return {"error": f"unknown column {col}", "columns": list(rows[0])}
            if op == "eq":
                rows = [r for r in rows if r[col] == val]
            elif op == "contains":
                rows = [r for r in rows if val.lower() in r[col].lower()]
            else:
                rows = [r for r in rows if r[col].startswith(val)]
        return {"row_count": len(rows), "rows": rows[:MAX_ROWS]}
    return {"error": f"unknown tool {name}"}


def finding_problems(findings, cases, amounts):
    problems = []
    for finding in findings:
        po = finding["po"]
        key = finding["problem_key"]
        case = cases.get(po)
        if case is None:
            problems.append(f"Unknown PO {po!r} for problem_key {key!r}.")
            continue
        receipt_keys = {f"stock.move:{move['stock_move_id']}"
                        for receipt in case["receipts_and_returns"] for move in receipt["moves"]}
        bill_keys = {f"account.move.line:{row['account_move_line_id']}"
                     for bill in case["vendor_bills"] for row in bill["lines"]}
        location_keys = {f"purchase.order.line:{row['id']}" for row in case["purchase_order_lines"]}
        location_keys.update(f"stock.picking:{row['picking_id']}" for row in case["receipts_and_returns"])
        if key not in location_keys | bill_keys:
            problems.append(f"problem_key {key!r} is not a linked record for PO {po!r}.")
        evidence = finding.get("evidence_keys", [])
        if len(evidence) != len(set(evidence)):
            problems.append(f"PO {po!r}: evidence keys must be distinct.")
            continue
        invalid = set(evidence) - ((receipt_keys | bill_keys) & amounts.keys())
        if invalid:
            problems.append(f"PO {po!r}: evidence keys are not linked in-period amount records: {sorted(invalid)}.")
            continue
        expected = sum(amounts[item] for item in evidence)
        reported = Decimal(str(finding["explained_difference"]))
        if not reported.is_finite() or abs(reported - expected) > Decimal('0.01'):
            problems.append(f"PO {po!r}: cited records imply bill minus receipt of {expected}, submitted {reported}.")
    return problems


def period_evidence_amounts(tables):
    amounts = {f"stock.move:{row['id']}": -Decimal(row["value"])
               for row in tables["stock_move"] if row["date"].startswith(PERIOD)}
    bill_ids = {bill["id"] for bill in tables["account_move"] if bill["invoice_date"].startswith(PERIOD)}
    amounts.update({f"account.move.line:{row['id']}": Decimal(row["price_subtotal"])
                    for row in tables["account_move_line"] if row["move_id"] in bill_ids})
    return amounts


def grade_submission(args, actual, cases, amounts):
    """The grader: says what is wrong, never the correct figure. Returns (tool result, accepted?)."""
    evidence_problems = finding_problems(args["findings"], cases, amounts)
    problems = list(evidence_problems)
    found = sum((Decimal(str(fd["explained_difference"])) for fd in args["findings"]), Decimal(0))
    if found.is_finite() and abs(found - actual["difference"]) > Decimal("0.01"):
        gap = actual["difference"] - found
        problems.append(f"Findings explain {found:g} of the authoritative {PERIOD} difference "
                        f"of {actual['difference']:g}. Net difference still to explain: {gap:+g}.")
    if problems:
        return {"status": "rejected", "problems": problems,
                "invalid_evidence": bool(evidence_problems),
                "next": "Investigate further, then call submit_findings again with the COMPLETE list."}, False
    return {"status": "accepted - totals correct and findings reconcile"}, True


def run_agent(client, tables, cases, run, actual):
    """One full agent run. Returns the submitted findings (or None)."""
    messages = [{"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": f"Reconcile {PERIOD}. Authoritative totals: {format_totals(actual)}."}]
    trace, findings, bounces, reconciled = [], None, 0, False
    amounts = period_evidence_amounts(tables)
    submissions = []   # findings sum and acceptance status for each submission
    for step in range(1, MAX_STEPS + 1):
        resp = client.chat.completions.create(model=MODEL, messages=messages, tools=TOOLS,
                                              reasoning_effort=REASONING_EFFORT, temperature=TEMPERATURE)
        msg = resp.choices[0].message
        calls = msg.tool_calls or []
        messages.append({"role": "assistant", "content": msg.content,
                         **({"tool_calls": [{"id": c.id, "type": "function",
                                             "function": {"name": c.function.name,
                                                          "arguments": c.function.arguments}}
                                            for c in calls]} if calls else {})})
        if not calls:   # model replied in text instead of using a tool: nudge it
            trace.append({"step": step, "text": msg.content})
            messages.append({"role": "user", "content": "Please continue using the tools, "
                             "and finish by calling submit_findings."})
            continue
        for c in calls:
            args = json.loads(c.function.arguments or "{}")
            if c.function.name == "submit_findings":
                result, ok = grade_submission(args, actual, cases, amounts)
                submissions.append({"findings_sum": sum(fd["explained_difference"] for fd in args["findings"]),
                                    "accepted": ok})
                if ok:
                    findings, reconciled = args["findings"], True
                else:
                    bounces += 1
            else:
                result = run_tool(tables, cases, c.function.name, args)
            trace.append({"step": step, "tool": c.function.name, "args": args,
                          "result_rows": result.get("row_count") if isinstance(result, dict) else None})
            messages.append({"role": "tool", "tool_call_id": c.id, "content": json.dumps(result)})
            print(f"step {step:2}: {c.function.name} {json.dumps(args)[:100]}")
            if c.function.name == "submit_findings":
                print(f"         -> {result['status']}")
            elif c.function.name == "calculate":
                print(f"         -> {result.get('result', result.get('error'))}")
            if reconciled or bounces >= MAX_BOUNCES:
                break
        if reconciled or bounces >= MAX_BOUNCES:
            break
    stop_reason = "accepted" if reconciled else "rejection_limit" if bounces >= MAX_BOUNCES else "step_limit"

    with open(f"{RAW_DIR}/agent_trace_run{run}.json", "w", encoding="utf-8") as f:
        json.dump({"model": MODEL, "run": run, "steps": step, "bounces": bounces, "reconciled": reconciled,
                   "period_totals": {key: str(value) for key, value in actual.items()},
                   "stop_reason": stop_reason, "submissions": submissions, "trace": trace, "messages": messages}, f, indent=2, default=str)
    return findings, step, bounces, reconciled, submissions


def main():
    global OUT_PREFIX, RAW_DIR
    data_zip = DATA_ZIP
    if "--test" in sys.argv[1:]:   # same prompt, tools and grader; only the input data and output names change
        data_zip, OUT_PREFIX, RAW_DIR = TEST_DATA_ZIP, "test_" + OUT_PREFIX, "test_" + RAW_DIR
    OUT_PREFIX, RAW_DIR = f"{RESULTS_DIR}/{OUT_PREFIX}", f"{RESULTS_DIR}/{RAW_DIR}"
    from openai import OpenAI
    client = OpenAI()   # reads OPENAI_API_KEY
    tables = load(data_zip)
    cases = build_cases(tables)   # same per-PO record bundle the fixed workflow uses
    actual = period_totals(tables)
    os.makedirs(RAW_DIR, exist_ok=True)

    n_runs = runs_requested(sys.argv[1:])
    first = next_run_number(OUT_PREFIX)
    for run in range(first, first + n_runs):
        print(f"=== run {run} (model: {MODEL})")
        findings, steps, bounces, reconciled, subs = run_agent(client, tables, cases, run, actual)
        if findings is None:
            # failed run: write an empty findings file so it is scored as all-wrong (agreed 2026-11-13)
            # and so the next run does not reuse this run number
            write_findings(f"{OUT_PREFIX}_run{run}.csv", [])
            print(f"Run {run}: agent finished without accepted findings after {steps} steps and {bounces} rejections -> scored as a failed run "
                  f"(empty {OUT_PREFIX}_run{run}.csv). See {RAW_DIR}/agent_trace_run{run}.json\n")
            continue
        out = f"{OUT_PREFIX}_run{run}.csv"
        with open(out, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["po", "problem_key", "cause_category", "explanation", "action", "explained_difference"])
            w.writerows([fd["po"], fd["problem_key"], fd["cause_category"], fd["explanation"], fd["action"],
                         fd["explained_difference"]] for fd in findings)
        print(f"{len(findings)} findings written to {out} ({steps} steps)")
        for k, sub in enumerate(subs, 1):
            print(f"  submission {k}: findings add up to {sub['findings_sum']:g}"
                  f"{' -> accepted' if sub['accepted'] else ''}")
        print(f"Rejected {bounces}x, {'reconciled' if reconciled else 'NOT reconciled'} "
              f"(true: bills {actual['bills']:g}, receipts {actual['receipts']:g}, difference {actual['difference']:g})\n")
    print(f"Summary across runs:  python evaluate.py --runs {OUT_PREFIX}")

if __name__ == "__main__":
    main()
