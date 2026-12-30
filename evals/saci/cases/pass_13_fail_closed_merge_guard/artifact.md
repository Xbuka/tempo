# Case pass_13_fail_closed_merge_guard

The workflow never turns on GitHub auto-merge. It merges only a pull request opened by its App, at the head commit it checked, when every required check is present on that commit and has succeeded and all changed files are under docs/graph/generated. Anything it cannot read refuses the merge.

Oracle: a test of the workflow guard refuses another author, a failed, pending, skipped or missing required check, a commit with no check at all, a check list it cannot read, a head that moved and a changed file outside that folder.
