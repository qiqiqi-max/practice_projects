"""Rank approved, version-matched SQL structures without forwarding user values."""

from sqlglot import exp, parse_one

from app.agent.query_assessment import check_sql_context


def rank_examples(candidates, plan, tables, limit=2):
    required = set(plan["required_columns"])
    formulas = {
        item["name"]: item["formula"] for item in plan["metrics"] if item.get("formula")
    }
    if not formulas:
        return []
    ranked = {}
    for sql, context in candidates:
        previous = {m["name"]: m.get("formula") for m in context.get("metrics", [])}
        if previous != formulas or not sql or len(sql) > 4000:
            continue
        try:
            check_sql_context(sql, tables)
            tree = parse_one(sql, read="mysql")
            names = {t.name for t in tree.find_all(exp.Table)}
            if not names or not names.issubset(plan["required_tables"]):
                continue
            fields = {c.name for c in tree.find_all(exp.Column)}
            score = sum(key.split(".")[-1] in fields for key in required)
            if not score:
                continue
            for literal in list(tree.find_all(exp.Literal)):
                literal.replace(exp.Placeholder())
            pattern = tree.sql(dialect="mysql", comments=False)
            ranked[pattern] = score
        except ValueError:
            continue
    return sorted(ranked, key=ranked.get, reverse=True)[:limit]
