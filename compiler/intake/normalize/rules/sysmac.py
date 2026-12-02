"""Rules for Omron Sysmac Studio (and KEYENCE KV) exports."""

from __future__ import annotations

from ...diagnostics import Located, SourceIndex
from ..base import Edit, Proposal, Rule, RuleContext, RuleSpec
from .structure import header_end

PARAMETER_BLOCKS = {"VAR_INPUT", "VAR_OUTPUT", "VAR_IN_OUT"}


def _function_parameters(context: RuleContext, function: str) -> list[tuple[str, str]] | None:
    for _, index in sorted(context.indices.items()):
        tokens = index.significant
        for i, token in enumerate(tokens[:-2]):
            if token.upper != "FUNCTION" or tokens[i + 1].upper != function:
                continue
            blocks: list[tuple[str, str]] = []  # (block keyword, parameter name)
            k = header_end(tokens, i, len(tokens))
            while k < len(tokens) and tokens[k].upper in VAR_BLOCKS:
                block = tokens[k].upper
                k += 1
                declaration_start = True
                while k < len(tokens) and tokens[k].upper != "END_VAR":
                    if block in PARAMETER_BLOCKS and declaration_start:
                        # name [, name] : type ... ;
                        while k + 1 < len(tokens) and tokens[k].is_word and tokens[k + 1].text in {":", ","}:
                            blocks.append((block, tokens[k].text))
                            k += 2 if tokens[k + 1].text == "," else 1
                            if tokens[k].text == ":":
                                break
                        declaration_start = False
                    if tokens[k].text == ";":
                        declaration_start = True
                    k += 1
                if k == len(tokens):
                    return None
                k += 1
            return blocks
    return None


def en_eno_parameters(context: RuleContext, function: str) -> list[str] | None:
    """Inputs and in-outs after an exported EN input and ENO output."""
    blocks = _function_parameters(context, function)
    if blocks is None or [(block, name.upper()) for block, name in blocks[:2]] != [
            ("VAR_INPUT", "EN"), ("VAR_OUTPUT", "ENO")]:
        return None
    if any(block == "VAR_OUTPUT" for block, _ in blocks[2:]):
        return None
    return [name for _, name in blocks[2:]]


def implicit_eno_parameters(context: RuleContext, function: str) -> list[str] | None:
    """Inputs and in-outs when ENO is the sole explicit output and EN is implicit."""
    blocks = _function_parameters(context, function)
    if blocks is None or [(block, name.upper()) for block, name in blocks if block == "VAR_OUTPUT"] != [
            ("VAR_OUTPUT", "ENO")]:
        return None
    if any(block == "VAR_INPUT" and name.upper() == "EN" for block, name in blocks):
        return None
    return [name for block, name in blocks if block in {"VAR_INPUT", "VAR_IN_OUT"}]


def _calls(index: SourceIndex, first: int, last: int):
    """Every ``name(...)`` in ``[first, last)``: (name, '(', top-level ',' list, ')') indices."""
    tokens = index.significant
    for k in range(first, last - 1):
        if tokens[k].kind != "identifier" or tokens[k + 1].text != "(" or tokens[k - 1].text == ".":
            continue
        depth, commas, j = 0, [], k + 1
        while j < last:
            depth += {"(": 1, "[": 1, ")": -1, "]": -1}.get(tokens[j].text, 0)
            if depth == 1 and tokens[j].text == ",":
                commas.append(j)
            if depth == 0:
                break
            j += 1
        if j < last:
            yield k, k + 1, commas, j


VAR_BLOCKS = {"VAR", "VAR_INPUT", "VAR_OUTPUT", "VAR_IN_OUT", "VAR_TEMP"}


class ImplicitEnoOutput(Rule):
    spec = RuleSpec(
        id="sysmac-implicit-eno-output",
        version=1,
        title="undeclared implicit ENO in a JiecLib function -> explicit BOOL output initialized TRUE",
        level="L2",
        dialects=frozenset({"sysmac"}),
        codes=frozenset({"E048"}),
        premise="JiecLib uses ENO as the function's error output: error paths set it FALSE and return, "
                "while successful paths leave the implicit output TRUE. The KEYENCE export omits its declaration.",
        not_applicable="An explicit ENO declaration, an ENO formal parameter at a call site, a non-function unit, "
                       "or a function without a conventional leading VAR section.",
        equivalence="An explicit BOOL output preserves assignments and ENO output bindings; setting TRUE before "
                    "the function body preserves the implicit success value, including repeated calls.",
        probe="sysmac-implicit-eno-output",
    )

    def propose(self, context: RuleContext, file: str, located: Located) -> Proposal | None:
        unit, token = located.unit, located.token
        if unit is None or unit.kind != "FUNCTION" or token is None or token.upper != "ENO":
            return None
        if "Could not resolve reference to eno" not in located.diagnostic.message:
            return None
        index = context.indices[file]
        tokens = index.significant
        first = index.significant_index(unit.start)
        last = index.significant_index(unit.end - 1)
        at = index.significant_index(token.start)
        if at + 1 < len(tokens) and tokens[at + 1].text == "=>":
            return None  # ENO names the callee's formal output, not this function's result.
        cursor = header_end(tokens, first, last)
        leading = None
        while cursor < last and tokens[cursor].upper in VAR_BLOCKS:
            if leading is None:
                leading = tokens[cursor].start
            cursor += 1
            while cursor < last and tokens[cursor].upper != "END_VAR":
                if tokens[cursor].upper == "ENO" and cursor + 1 < last and tokens[cursor + 1].text in {":", ","}:
                    return None
                cursor += 1
            if cursor == last:
                return None
            cursor += 1
        if leading is None or cursor >= last:
            return None
        text = index.text
        var_line = text.rfind("\n", 0, leading) + 1
        body_start = tokens[cursor].start
        body_line = text.rfind("\n", 0, body_start) + 1
        if text[var_line:leading].strip() or text[body_line:body_start].strip():
            return None
        indent = text[var_line:leading]
        body_indent = text[body_line:body_start]
        edits = [Edit(file, var_line, var_line, f"{indent}VAR_OUTPUT eno : BOOL; END_VAR\n"),
                 Edit(file, body_line, body_line, f"{body_indent}eno := TRUE;\n")]
        return Proposal(self.spec, (self.spec.id, file, unit.start), edits)


class EnEnoCall(Rule):
    spec = RuleSpec(
        id="sysmac-en-eno-call",
        version=2,
        title="calls of a function exported with en/eno -> explicit missing EN/ENO bindings",
        level="L2",
        dialects=frozenset({"sysmac"}),
        codes=frozenset({"E032", "E037"}),
        premise="Sysmac functions have the execution condition EN (input, default TRUE) and ENO (output), and "
                "'when you call a FUN instruction from structured text, omit the EN input variable' (NJ/NX-series "
                "Instructions Reference Manual W502, Common Variables). The export declares them as the first "
                "parameters (en : BOOL input, eno : BOOL output), so RuSTy binds the ST call's first argument "
                "to en, and the pinned RuSTy requires every parameter of a function call.",
        not_applicable="Mixed positional/named calls, missing ordinary inputs or in-outs, duplicate or unknown "
                       "formal names, and functions with outputs besides eno.",
        equivalence="An omitted EN is passed as TRUE, the Sysmac ST default. Existing named bindings are "
                    "preserved; positional inputs retain declaration order. An omitted ENO is received in a "
                    "fresh BOOL variable that the caller does not read.",
        probe="sysmac-en-eno-call",
    )

    def propose(self, context: RuleContext, file: str, located: Located) -> Proposal | None:
        unit = located.unit
        if unit is None:
            return None
        index = context.indices[file]
        tokens = index.significant
        first, last = index.significant_index(unit.start), index.significant_index(unit.end)
        calls, triggered = [], False
        for name, opening, commas, closing in _calls(index, first, last):
            parameters = en_eno_parameters(context, tokens[name].upper)
            if parameters is None:
                continue
            starts = [opening + 1, *(comma + 1 for comma in commas)] if closing > opening + 1 else []
            formals = [(tokens[start].upper, tokens[start + 1].text) for start in starts
                       if start + 1 < closing and tokens[start].is_word
                       and tokens[start + 1].text in {":=", "=>"}]
            if formals:
                names = {key: operator for key, operator in formals}
                if len(formals) != len(starts) or len(names) != len(formals):
                    continue
                if set(names) - {"EN", "ENO"} != {parameter.upper() for parameter in parameters}:
                    continue
                if any((key == "ENO") != (operator == "=>") for key, operator in formals):
                    continue
                missing_en, missing_eno = "EN" not in names, "ENO" not in names
                if not missing_en and not missing_eno:
                    continue
                positional = False
            elif len(starts) == len(parameters):
                missing_en = missing_eno = positional = True
            else:
                continue
            calls.append((opening, commas, closing, parameters, positional, missing_en, missing_eno))
            triggered |= tokens[name].start <= located.offset <= tokens[closing].end
        if not triggered:
            return None
        need_eno = any(missing_eno for *_, missing_eno in calls)
        fresh = context.fresh_name("ENO", "__SYSMAC") if need_eno else None
        edits = []
        if fresh is not None:
            insert = next((tokens[k].start for k in range(first + 1, last)
                           if tokens[k].is_word and tokens[k].upper in VAR_BLOCKS), None)
            if insert is None:
                return None
            edits.append(Edit(file, insert, insert, f"VAR {fresh} : BOOL; END_VAR\n"))
        for opening, commas, closing, parameters, positional, missing_en, missing_eno in calls:
            if positional:
                head = f"en := TRUE, eno => {fresh}" + (f", {parameters[0]} := " if parameters else "")
                edits.append(Edit(file, tokens[opening].end, tokens[opening].end, head))
                for comma, parameter in zip(commas, parameters[1:]):
                    edits.append(Edit(file, tokens[comma].end, tokens[comma].end, f" {parameter} :="))
            else:
                if missing_en:
                    edits.append(Edit(file, tokens[opening].end, tokens[opening].end, "en := TRUE, "))
                if missing_eno:
                    edits.append(Edit(file, tokens[closing].start, tokens[closing].start, f", eno => {fresh}"))
        return Proposal(self.spec, (self.spec.id, file, unit.start), edits, note=f"{len(calls)} calls")


class ImplicitEnoCall(Rule):
    spec = RuleSpec(
        id="sysmac-implicit-eno-call",
        version=1,
        title="call of a function with an implicit ENO output -> bind ENO and name positional inputs",
        level="L2",
        dialects=frozenset({"sysmac"}),
        codes=frozenset({"E032", "E031", "E131"}),
        premise="The JiecLib caller may omit an unused implicit ENO output. RuSTy requires an explicit output "
                "binding and positional arguments collide with a later named output binding.",
        not_applicable="Calls with an explicit EN input, another output, an existing ENO binding, mixed argument "
                       "styles, or a positional count that differs from the callee's inputs and in-outs.",
        equivalence="Each input or in-out retains its declared binding; the unused ENO value is received in a "
                    "fresh local BOOL that the caller does not read.",
        probe="sysmac-implicit-eno-call",
    )

    def propose(self, context: RuleContext, file: str, located: Located) -> Proposal | None:
        unit = located.unit
        if unit is None:
            return None
        index = context.indices[file]
        tokens = index.significant
        first, last = index.significant_index(unit.start), index.significant_index(unit.end)
        calls = []
        triggered = False
        for name, opening, commas, closing in _calls(index, first, last):
            parameters = implicit_eno_parameters(context, tokens[name].upper)
            if parameters is None:
                continue
            starts = [opening + 1, *(comma + 1 for comma in commas)] if closing > opening + 1 else []
            formal = [tokens[start].text for start in starts if start + 1 < closing and
                      tokens[start].is_word and tokens[start + 1].text == ":="]
            if len(formal) == len(starts):
                if len(formal) != len(parameters) or {item.upper() for item in formal} != {
                        item.upper() for item in parameters}:
                    continue
                positional = False
            elif not formal and len(starts) == len(parameters):
                positional = True
            else:
                continue
            calls.append((opening, commas, closing, parameters, positional))
            triggered |= tokens[name].start <= located.offset <= tokens[closing].end
        if not triggered:
            return None
        insert = next((tokens[k].start for k in range(first + 1, last)
                       if tokens[k].is_word and tokens[k].upper in VAR_BLOCKS), None)
        if insert is None:
            return None
        fresh = context.fresh_name("ENO", "__SYSMAC")
        edits = [Edit(file, insert, insert, f"VAR {fresh} : BOOL; END_VAR\n")]
        for opening, commas, closing, parameters, positional in calls:
            if positional and parameters:
                edits.append(Edit(file, tokens[opening].end, tokens[opening].end, f"{parameters[0]} := "))
                for comma, parameter in zip(commas, parameters[1:]):
                    edits.append(Edit(file, tokens[comma].end, tokens[comma].end, f" {parameter} := "))
            suffix = (", " if closing > opening + 1 else "") + f"eno => {fresh}"
            edits.append(Edit(file, tokens[closing].start, tokens[closing].start, suffix))
        return Proposal(self.spec, (self.spec.id, file, unit.start), edits, note=f"{len(calls)} calls")
