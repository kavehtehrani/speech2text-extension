import Meta from "gi://Meta";
import Shell from "gi://Shell";
import * as Main from "resource:///org/gnome/shell/ui/main.js";
import { log } from "./resourceUtils.js";

export class KeybindingManager {
  constructor(extensionCore) {
    this.extensionCore = extensionCore;
    this.currentKeybinding = null;
  }

  setupKeybinding() {
    // Remove existing keybinding if it exists
    Main.wm.removeKeybinding("toggle-recording");

    // Get shortcut from settings
    let shortcuts = this.extensionCore.settings.get_strv("toggle-recording");

    // An empty list means the user removed the shortcut in settings, so leave it
    // unbound. Writing a default back here undid that removal on the next
    // enable. A first run never lands here: get_strv returns the schema default
    // until the key is explicitly written.
    if (shortcuts.length === 0) {
      this.currentKeybinding = null;
      log.debug("No shortcut configured, keybinding not registered");
      return;
    }
    this.currentKeybinding = shortcuts[0];

    // IGNORE_AUTOREPEAT: holding the shortcut otherwise fires this handler on
    // every key repeat, and each call tried to start another recording.
    Main.wm.addKeybinding(
      "toggle-recording",
      this.extensionCore.settings,
      Meta.KeyBindingFlags.IGNORE_AUTOREPEAT,
      Shell.ActionMode.NORMAL,
      () => {
        log.debug("Keyboard shortcut triggered");
        // Use direct reference to this extension instance
        this.extensionCore.toggleRecording();
      }
    );
    log.debug(`Keybinding registered: ${this.currentKeybinding}`);
  }

  cleanup() {
    // Remove keybinding
    Main.wm.removeKeybinding("toggle-recording");
    this.currentKeybinding = null;
  }
}
