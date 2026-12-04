import Clutter from "gi://Clutter";
import St from "gi://St";
import * as Main from "resource:///org/gnome/shell/ui/main.js";
import * as PanelMenu from "resource:///org/gnome/shell/ui/panelMenu.js";
import * as PopupMenu from "resource:///org/gnome/shell/ui/popupMenu.js";
import * as MessageTray from "resource:///org/gnome/shell/ui/messageTray.js";

import { SettingsDialog } from "./settingsDialog.js";
import { ServiceSetupDialog } from "./setupDialog.js";
import { ShortcutCapture } from "./shortcutCapture.js";
import { log } from "./resourceUtils.js";
import { PANEL } from "./constants.js";

export class UIManager {
  constructor(extensionCore) {
    this.extensionCore = extensionCore;
    this.icon = null;
    this.iconWidget = null;
    this.processingLabel = null;
    this.settingsDialog = null;
    // Everything below can be on screen when the extension is disabled (a screen
    // lock does that). Dialogs add a fullscreen reactive overlay, so one left
    // behind swallows all input with nothing alive to close it, and a leftover
    // notification would call back into torn-down code when clicked.
    this.setupDialog = null;
    this.shortcutCapture = null;
    this._notifications = new Set();
  }

  initialize() {
    // Create the panel button
    this.icon = new PanelMenu.Button(0.0, "Speech2Text Indicator");

    // Container to hold icon and processing indicator
    const iconBox = new St.BoxLayout({
      style_class: "panel-status-indicators-box",
    });

    // Set up the icon
    this.iconWidget = new St.Icon({
      icon_name: PANEL.ICON_NAME,
      style_class: "system-status-icon",
    });
    iconBox.add_child(this.iconWidget);

    // Processing label (hidden by default)
    this.processingLabel = new St.Label({
      text: "...",
      style: "font-weight: bold; margin-left: 2px;",
      y_align: Clutter.ActorAlign.CENTER,
    });
    this.processingLabel.hide();
    iconBox.add_child(this.processingLabel);

    this.icon.add_child(iconBox);

    // Create popup menu
    this.createPopupMenu();

    // Add click handler for left-click recording toggle
    this._setupClickHandler();

    // Add to panel (remove existing first to avoid conflicts)
    this._addToPanel();
  }

  createPopupMenu() {
    // Settings menu item
    let settingsItem = new PopupMenu.PopupMenuItem("Settings");
    settingsItem.connect("activate", () => {
      this.showSettingsWindow();
    });
    this.icon.menu.addMenuItem(settingsItem);

    // Setup Guide menu item
    let setupItem = new PopupMenu.PopupMenuItem("Setup");
    setupItem.connect("activate", () => {
      this.showServiceSetupDialog("Manual setup guide requested");
    });
    this.icon.menu.addMenuItem(setupItem);
  }

  _setupClickHandler() {
    this.icon.connect("button-press-event", (actor, event) => {
      const buttonPressed = event.get_button();

      if (buttonPressed === 1) {
        // Left click - toggle recording
        this.icon.menu.close(true);
        log.debug("Click handler triggered");

        // Use direct reference to this extension instance
        this.extensionCore.toggleRecording();
        return Clutter.EVENT_STOP;
      } else if (buttonPressed === 3) {
        // Right click - show menu
        return Clutter.EVENT_PROPAGATE;
      }

      return Clutter.EVENT_STOP;
    });
  }

  _addToPanel() {
    try {
      // Remove any existing indicator first
      Main.panel.statusArea["speech2text-indicator"]?.destroy();
      delete Main.panel.statusArea["speech2text-indicator"];
    } catch (e) {
      log.debug("No existing indicator to remove:", e.message);
    }

    Main.panel.addToStatusArea("speech2text-indicator", this.icon);
  }

  showProcessingState() {
    if (this.processingLabel) {
      this.processingLabel.show();
    }
  }

  hideProcessingState() {
    if (this.processingLabel) {
      this.processingLabel.hide();
    }
  }

  showSettingsWindow() {
    if (!this.extensionCore.settings) {
      console.error("Extension not properly enabled, cannot show settings");
      return;
    }

    if (!this.settingsDialog) {
      this.settingsDialog = new SettingsDialog(this.extensionCore);
    }
    this.settingsDialog.show();
  }

  showServiceSetupDialog(errorMessage) {
    this.setupDialog?.close();
    this.setupDialog = new ServiceSetupDialog(this.extensionCore, errorMessage);
    this.setupDialog.show();
  }

  notify(title, message) {
    Main.notify(title, message);
  }

  /**
   * Show a clickable notification (GNOME Shell 46–49).
   * Falls back to Main.notify if MessageTray API changes.
   */
  showActionableNotification(title, message, onActivate) {
    try {
      // Follow the upstream docs for GNOME Shell extensions:
      // https://gjs.guide/extensions/topics/notifications.html#notifications
      const source = MessageTray.getSystemSource?.();
      if (!source) {
        Main.notify(title, message);
        return;
      }

      const notification = new MessageTray.Notification({
        source,
        title,
        body: message,
        iconName: PANEL.ICON_NAME,
        urgency: MessageTray.Urgency?.NORMAL ?? undefined,
      });

      // Connect click activation (works across versions).
      if (onActivate) {
        const handler = () => {
          try {
            onActivate();
          } catch (e) {
            console.error("Notification activation handler failed:", e);
            Main.notify(
              "Speech2Text Error",
              "Failed to open transcription view."
            );
          }
        };

        notification.connect("activated", handler);

        // Add an explicit action button where supported (more reliable than body click).
        if (typeof notification.addAction === "function") {
          notification.addAction("View", handler);
        }
      }

      this._notifications.add(notification);
      notification.connect("destroy", () =>
        this._notifications.delete(notification)
      );
      source.addNotification?.(notification);
    } catch (e) {
      console.error("Failed to show actionable notification:", e);
      Main.notify(title, message);
    }
  }

  captureNewShortcut(callback) {
    this.shortcutCapture?.cleanup();
    this.shortcutCapture = new ShortcutCapture();
    this.shortcutCapture.capture(callback);
  }

  // One failure must not stop the rest of cleanup(), above all the panel icon.
  _closeQuietly(what, closeFn) {
    try {
      closeFn();
    } catch (error) {
      log.debug(`Error closing ${what}: ${error.message}`);
    }
  }

  cleanup() {
    log.debug("Closing dialogs and notifications");
    this._closeQuietly("settings dialog", () => this.settingsDialog?.close());
    this.settingsDialog = null;
    this._closeQuietly("setup dialog", () => this.setupDialog?.close());
    this.setupDialog = null;
    this._closeQuietly("shortcut capture", () => this.shortcutCapture?.cleanup());
    this.shortcutCapture = null;
    // Ours only: the system source is shared with the rest of the shell.
    for (const notification of [...this._notifications]) {
      this._closeQuietly("notification", () => notification.destroy());
    }
    this._notifications.clear();

    // Clean up panel icon first (CRITICAL for avoiding conflicts)
    try {
      if (this.icon) {
        log.debug("Removing panel icon from status area");
        this.icon.destroy();
        this.icon = null;
      }

      // Remove from status area to prevent conflicts
      if (Main.panel.statusArea["speech2text-indicator"]) {
        log.debug("Cleaning up status area indicator");
        Main.panel.statusArea["speech2text-indicator"].destroy();
        delete Main.panel.statusArea["speech2text-indicator"];
      }
    } catch (error) {
      log.warn("Error cleaning up panel icon:", error.message);
      // Force cleanup even if there are errors
      this.icon = null;
      try {
        delete Main.panel.statusArea["speech2text-indicator"];
      } catch (e) {
        // Ignore secondary cleanup errors
      }
    }
  }
}
