# Case fail_13_fail_open_merge_guard

The workflow never turns on GitHub auto-merge. It merges only a pull request opened by its App, at the head commit it checked, with every gate green and all changed files under docs/graph/generated.

Oracle: a test of the workflow guard refuses another author, a red gate, a head that moved and a changed file outside that folder.
