# A returned value without a reader

A function is called, so every reachability check takes it for alive. But it returns two values and all its callers use one. Whatever is computed only for the other may run for nothing.

```python
def f(rows):
    tail = rows[1:]
    return len(rows), tail


def main():
    size, _tail = f([1])
    print(size)


main()
```

```text
reachability/unread-result (info)
f: no reader found for value 2 of 2 (tail)
called at app.py:7
```

`deadcode scan` lists every such place; `deadcode scan --changed --compare-branch BASE` lists only those the change has added, which is the useful way to read it. A hint costs no points and does not fail `ci`, unless you raise its severity. Silence one with `# ai-slop: ignore[unread-result]` on the `def` line, all of them with `reachability/unread-result: off` under `rules:` in `.deadcode.yml`.

**It names a place, not lines to delete.** Follow the value back and see what runs only for it. Often that is nothing: the value is printed, checked or needed for another result as well. Before removing code, look for side effects, shared computations and exceptions that reject bad input. Sometimes the value was meant to be used, and its absence is the bug.

## How it decides

- **Who reads.** Any call of the same name, in any Python file git knows about, counts as a reader of the values it unpacks into a name it later loads, or takes by index. Any other use it recognises counts as reading everything. Tests are not readers.
- **Who calls.** A hint needs a call that certainly reaches this function: in its own file, or in a file that says `from module import name`, when no other file could be that module. Otherwise the rule stays silent.

## What it does not see

- A function that returns one value, or a different number of values in different places: `return expensive()` is never checked.
- Methods, decorated functions, functions passed as a value or named in a string, functions named like a Python builtin.
- A function called from other files only, and only as `module.f()`, under another name, through a package that re-exports it or through a star import. The same goes for a module imported from a folder that `import_roots` does not list.
- `pair = f(x)` followed by `pair[0]`; `f(x)[-1]`.
- A field of a returned dictionary or object; an attribute that is written and never read; a parameter nobody passes.
- A wrapper that hands every value on: the hint appears at the wrapper only.
- Files outside the configured source roots: readers are sought there, hints are not given.

## Where it can be wrong

- The value is read in a way the text does not show: `sys._getframe().f_locals`, a library that looks local variables up by name (`query` in pandas, DuckDB), a function name built at run time, a notebook, a shell script, a file git does not know, a user of your library.
- With several `return` statements the names come from one of them. Trust the number of the value.
- A function that only calls itself gets a hint about its value, though the whole function is unused.

## Measured

- 20 repositories, 31 snapshots: 58 distinct places, copies of a file counted once, each compared with its calls by the author, none wrong. Behind 3 of them 5 or more lines ran for nothing, behind 12 fewer; in 43 there was nothing to remove.
- Nine of these repositories, an older and a newer snapshot each, 4,187 commits apart in total: 11 new places, 5 of them backup copies of one file.
- 11,513 random multi-file programs: in each of 11,416 named places the value was replaced by an object that fails on any touch, and no output changed. The same object in place of the values that are read was noticed 10,904 times. In 2,500 programs with an unused copy of the module next to it, all 3,149 calls that ran led to the named function.
- Processor time of a whole `scan`: 1.1-1.4 times the previous one.
