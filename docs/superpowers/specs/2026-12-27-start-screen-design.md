# Start screen and prompt tidy-up

Approved in conversation on 2026-12-27.

**Why:** on Windows with plugins on, the first screen is hard to read. What a
SessionStart hook says starts at the left edge from its second line on, the
prompt has nothing setting it apart, and the banner is thirteen rows of facts
most of which nobody needs at start-up.

## What changes

1. **Hook messages** (`hooks.say`). A `systemMessage` is a note, not a warning:
   `◆ <who>  <first line> … +N lines (Ctrl+O)` on one row, whole when it fits.
   Ctrl+O opens it, indented and in its own colours; any other escape is dropped. A failure stays `⚠`,
   names the whole command and where the hook comes from (plugin name or
   settings file), and every row of it is indented.
2. **Prompt.** A grey rule above and below the line being typed, both gone once
   it is sent. While the prompt is open the whole box is at the bottom of the
   terminal (asked for after the first version, which kept it under the text). The short notes that were on the right of the first row
   (`copied`, `Press Ctrl+C again to quit`) would be hidden by the rule, so they
   take the place of the mode line while they last.
   The completion menu for `/` and `@` opens above the box, which does not move.
3. **Banner.** `model`, `workspace` with git, and `loaded` with the counts;
   `rules` and `memory` only when there are any. No rule under it: the prompt
   brings its own.
4. **Mode line.** `▌▌` in place of `⏸`, which Windows Terminal draws as an emoji
   over the next letter. What is typed and sent starts at the left edge.

## Approaches

- *Ctrl+O:* recording a note in the transcript's turns was rejected - a turn
  that exists only for a hook makes a session loaded without a record look as
  if it had one. The note travels in the row's mark (`screen.tag`) instead.
- *Prompt:* prompt_toolkit's `show_frame` draws a full box; the user asked for
  two rules.

## Not included

Start-up notes are not drawn again after the terminal is resized, as before.
