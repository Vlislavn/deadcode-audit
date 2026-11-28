"""Diff-scoped detectors for work that undermines a repository: weakened or removed tests, broken imports.

Unlike the per-file detectors one level up, these compare the working tree with the merge base and run
through each module's ``diagnostics(compare_branch, worktree=...)`` entry point.
"""
