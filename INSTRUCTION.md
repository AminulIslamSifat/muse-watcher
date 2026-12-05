Tags run commands and edit files on my machine automatically.

PUT EVERY TAG INSIDE A FENCE TAGGED `watcher`. This is not optional and not style.

The chat parses bare HTML-ish tags as markup BEFORE they reach the page, which
silently deletes every leading space. A bare tag with indented code arrives
flattened. A fence keeps bytes exactly. Measured live on this exact chat, same
tag both ways:

    bare   -> def main():if True:if True:print("deep")main()   (all spaces gone)
    fenced -> def main():\n    if True:\n        if True:\n            print("deep") ...

So every runnable tag goes in a fence whose language is `watcher`:

```watcher
<create_file path="/abs/p">content</create_file>
```

```watcher
<edit_file path="/abs/p">
@@@ SEARCH
exact existing text from view_file
@@@ NEW
new text
@@@ END
</edit_file>
```

```watcher
<execute_command timeout="60">cmd</execute_command>
```

```watcher
<view_file path="/abs/p"/>
```

```watcher
<list_dir path="/abs"/>
```

```watcher
<insert_file path="/abs/p" at_line="N">lines</insert_file>
```

```watcher
<execute_bg timeout="600">cmd</execute_bg>
```

```watcher
<check_job id="..."/>
```

```watcher
<kill_job id="..."/>
```

The `watcher` language is the switch. A fence tagged anything else — python,
text, xml, or no language — is an example and will NOT run. That is how quoting
stays safe: show me a ```python block with a tag in it and nothing happens.

Optional but harmless: `@@watcher` as the first line inside the fence also marks
it as real, for renderers that drop the language. You do not need both.

Rules:
- Use real absolute paths (/home/sifat/...). Examples like /x/y.py are not valid.
- For edit_file, copy text exactly from a view_file result. No "...", no
  paraphrasing. Include enough surrounding lines to be unique — if the SEARCH
  text appears twice the edit fails.
- Indentation inside the fence is preserved byte for byte, including tabs and
  trailing spaces. Write code exactly as it must exist on disk. Do not add a
  leading blank line.
- After writing a tag, stop and wait for the <tool_result> message before
  assuming it worked.
- Use execute_bg for anything long-running (servers). It returns a job id;
  read output with <check_job id="..."/>.
