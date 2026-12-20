# Electron / Chromium accessibility on Linux

Chromium and Electron apps (VS Code, Brave, Discord, Slack, Claude Desktop, ROSE Desktop) show an empty
AT-SPI tree on Linux unless they are started with `--force-renderer-accessibility`, or (Electron only) with
the environment variable `ACCESSIBILITY_ENABLED=1`. With an empty tree, ROSE's `ui_*` tools see nothing and
fall back to screenshots and OCR.

## What ROSE does

- `open_app` and `open_project` start Chromium/Electron apps with both the switch and the variable.
  Turn it off with `electron_accessibility = false` in `~/.config/rose/config.toml`.
- ROSE Desktop (`desktop/main.js`) always turns it on for itself.
- `a11y_doctor` lists running apps that show windows but have an empty tree, and says whether each one was
  started without the switch.

An app that is already running ignores the switch: a new window from `code <folder>` reuses the running
VS Code. Quit the app (save your work first), then start it again through ROSE.

## Making it permanent for apps started outside ROSE

ROSE does not edit these files. Do it by hand if you want it.

1. Copy the system launcher into your own folder. Your copy takes priority over the system one, and a
   package update will not overwrite it:

   ```sh
   cp /usr/share/applications/code.desktop ~/.local/share/applications/
   ```

2. In the copy, add the switch to every `Exec=` line, just after the program:

   ```ini
   Exec=/usr/share/code/code --force-renderer-accessibility %F
   ```

   For Electron apps you can also set the variable instead: `Exec=env ACCESSIBILITY_ENABLED=1 /usr/bin/slack %U`.

3. Run `update-desktop-database ~/.local/share/applications`. Then quit the app fully and start it again.

The Brave web-app launchers in `~/.local/share/applications` already have the switch.

Check with `a11y_doctor` (or `ui_list("<app>")`) that the app now shows its controls.
