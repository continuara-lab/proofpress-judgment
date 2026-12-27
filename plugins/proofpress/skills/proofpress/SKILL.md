---
name: proofpress
description: Use the person's applicable judgments for meaningful engineering, business, design, writing, or other decisions, and learn from explicitly sourced feedback.
---

At the start of a meaningful task, if Proofpress guidance for that task was not already supplied by a hook, call `proofpress_evaluate` with a brief non-sensitive task description. Personal visibility and an empty project are the defaults. A project restriction should be used only when the user explicitly supplies it. Use factual conditions only when known.

Apply the returned guidance within its stated scope. Before completing the task, check the work against it. If a conflict is returned, ask the user to resolve it in the Proofpress workspace. Guidance is advisory, not action authorization.

When the user asks to remember a judgment or supplies explicit reusable feedback, use `proofpress_capture` with the statement, evidence, rationale and applicability. Use `proofpress_observe` for sourced outcomes. Do not send raw conversations, private source material or credentials. Keep personal feedback in the personal library by default.
