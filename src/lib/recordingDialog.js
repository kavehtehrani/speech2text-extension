import Clutter from "gi://Clutter";
import GLib from "gi://GLib";
import St from "gi://St";
import * as Main from "resource:///org/gnome/shell/ui/main.js";
import * as Config from "resource:///org/gnome/shell/misc/config.js";

import { COLORS, STYLES } from "./constants.js";
import { isWaylandCompositor } from "./compat.js";
import { createHoverButton, createHorizontalBox } from "./uiUtils.js";
import { Waveform } from "./waveform.js";
import {
  cleanupChromeWidget,
  cleanupRecordingModal,
  centerWidgetOnMonitor,
  log,
} from "./resourceUtils.js";

// Enhanced recording dialog for D-Bus version (matches original design)
export class RecordingDialog {
  constructor(onCancel, onInsert, onStop, maxDuration = 60, options = {}) {
    log.debug("DBusRecordingDialog constructor called");

    this.onCancel = onCancel;
    this.onInsert = onInsert;
    this.onStop = onStop;
    this.maxDuration = maxDuration;
    this.allowInsert = options?.allowInsert !== false;
    this.startTime = null;
    this.elapsedTime = 0;
    this.timerInterval = null;
    this.focusTimeoutId = null;
    this.buttonFocusTimeoutId = null;
    this.openFocusTimeoutId = null;
    this.cleanupTimeoutId = null;
    this.delayedCleanupTimeoutId = null;
    this.centerTimeoutId = null;
    this.isPreviewMode = false;
    this.transcribedText = "";

    this._buildDialog();
  }

  _buildDialog() {
    try {
      // Create modal barrier
      this.modalBarrier = new St.Widget({
        style: `background-color: ${COLORS.TRANSPARENT_BLACK_30};`,
        reactive: true,
        can_focus: true,
        track_hover: true,
      });

      // Main dialog container (matches original design)
      this.container = new St.Widget({
        style_class: "recording-dialog",
        style: `
          background-color: ${COLORS.TRANSPARENT_BLACK_85};
          border-radius: ${STYLES.DIALOG_BORDER_RADIUS};
          padding: ${STYLES.DIALOG_PADDING};
          border: ${STYLES.DIALOG_BORDER};
          min-width: 450px;
          max-width: 600px;
        `,
        layout_manager: new Clutter.BoxLayout({
          orientation: Clutter.Orientation.VERTICAL,
          spacing: 20,
        }),
        reactive: true,
        can_focus: true,
      });

      this._buildRecordingUI();
    } catch (error) {
      console.error("Error building dialog:", error);
      throw error;
    }
  }

  _buildRecordingUI() {
    // Clear existing content
    this.container.remove_all_children();

    // Recording header
    const headerBox = new St.BoxLayout({
      style: "spacing: 15px;",
      x_align: Clutter.ActorAlign.CENTER,
      y_align: Clutter.ActorAlign.CENTER,
      x_expand: false,
    });

    this.recordingIcon = new St.Label({
      text: "🎤",
      style: "font-size: 48px; text-align: center;",
      y_align: Clutter.ActorAlign.CENTER,
    });

    this.recordingLabel = new St.Label({
      text: "Recording...",
      style: `font-size: 20px; font-weight: bold; color: ${COLORS.WHITE};`,
      y_align: Clutter.ActorAlign.CENTER,
    });

    headerBox.add_child(this.recordingIcon);
    headerBox.add_child(this.recordingLabel);

    this.waveform = new Waveform();

    // Progress bar container (larger and more prominent)
    this.progressContainer = new St.Widget({
      style: `
        background-color: rgba(255, 255, 255, 0.2);
        border-radius: 15px;
        height: 30px;
        width: 280px;
        margin: 15px 0;
      `,
    });

    // Progress bar fill (explicitly positioned to start from left)
    this.progressBar = new St.Widget({
      style: `
        background-color: ${COLORS.PRIMARY};
        border-radius: 15px 0px 0px 15px;
        height: 30px;
        width: 0px;
      `,
    });

    // Position the progress bar at the left edge
    this.progressBar.set_position(0, 0);

    // Time display overlaid on the progress bar (right side)
    this.timeDisplay = new St.Label({
      text: this.formatTimeDisplay(0, this.maxDuration),
      style: `
        font-size: 14px; 
        color: white; 
        font-weight: bold;
        text-shadow: 1px 1px 2px rgba(0,0,0,0.8);
        padding: 0 12px;
      `,
    });

    // Position the time display on the right side
    this.timeDisplay.set_position(280 - 160, 8); // Adjust position for right alignment

    this.progressContainer.add_child(this.progressBar);
    this.progressContainer.add_child(this.timeDisplay);

    // Instructions
    this.instructionLabel = new St.Label({
      text: "Speak now\nPress Enter to process, Escape to cancel.",
      style: `font-size: 16px; color: ${COLORS.LIGHT_GRAY}; text-align: center;`,
    });

    // Buttons
    this.stopButton = createHoverButton(
      "Stop Recording",
      COLORS.DANGER,
      "#ff6666"
    );

    this.cancelButton = createHoverButton(
      "Cancel",
      COLORS.SECONDARY,
      COLORS.DARK_GRAY
    );

    // Connect button events
    this.stopButton.connect("clicked", () => {
      log.debug("Stop button clicked!");
      // Trigger the stop recording via the parent extension
      if (this.onStop) {
        this.onStop();
      }
    });

    this.cancelButton.connect("clicked", () => {
      log.debug("Cancel button clicked!");
      this.close();
      this.onCancel?.();
    });

    // Keyboard handling
    this.keyboardHandlerId = this.modalBarrier.connect(
      "key-press-event",
      (actor, event) => {
        const keyval = event.get_key_symbol();
        if (keyval === Clutter.KEY_Escape) {
          this.close();
          this.onCancel?.();
          return Clutter.EVENT_STOP;
        } else if (
          keyval === Clutter.KEY_Return ||
          keyval === Clutter.KEY_KP_Enter
        ) {
          if (!this.isPreviewMode) {
            // Trigger the stop recording
            if (this.onStop) {
              this.onStop();
            }
          }
          return Clutter.EVENT_STOP;
        }
        return Clutter.EVENT_PROPAGATE;
      }
    );

    // Add to content box with proper alignment
    this.container.add_child(headerBox);
    headerBox.set_x_align(Clutter.ActorAlign.CENTER);

    this.container.add_child(this.waveform.actor);
    this.container.add_child(this.progressContainer);
    this.container.add_child(this.instructionLabel);
    this.container.add_child(this.stopButton);
    this.container.add_child(this.cancelButton);

    // Add to modal barrier
    this.modalBarrier.add_child(this.container);
  }

  formatTimeDisplay(elapsed, maximum) {
    const formatTime = (seconds) => {
      const mins = Math.floor(seconds / 60);
      const secs = seconds % 60;
      return `${mins}:${secs.toString().padStart(2, "0")}`;
    };

    const remaining = Math.max(0, maximum - elapsed);
    return `${formatTime(elapsed)} / ${formatTime(maximum)} (${formatTime(
      remaining
    )} left)`;
  }

  updateTimeDisplay() {
    if (!this.startTime) return;

    this.elapsedTime = Math.floor((Date.now() - this.startTime) / 1000);

    // Update time text
    this.timeDisplay.set_text(
      this.formatTimeDisplay(this.elapsedTime, this.maxDuration)
    );

    // Update progress bar (280px is the container width)
    const progress = Math.min(this.elapsedTime / this.maxDuration, 1.0);
    const progressWidth = Math.floor(280 * progress);

    // Determine color based on progress
    let barColor = COLORS.PRIMARY;

    if (progress > 0.8) {
      barColor = progress > 0.95 ? COLORS.DANGER : COLORS.WARNING;
    }

    // Update progress bar fill
    const borderRadius = progress >= 1.0 ? "15px" : "15px 0px 0px 15px";

    this.progressBar.set_style(`
      background-color: ${barColor};
      border-radius: ${borderRadius};
      height: 30px;
      width: ${progressWidth}px;
    `);

    // Update text style to match the progress bar
    this.timeDisplay.set_style(`
      font-size: 14px; 
      color: white; 
      font-weight: bold;
      text-shadow: 1px 1px 2px rgba(0,0,0,0.8);
      padding: 0 12px;
    `);
  }

  showAudioLevel(level) {
    this.waveform?.push(level);
  }

  showProcessing() {
    log.debug("Showing processing state");
    this.waveform?.stop();

    // Update the recording label to show processing
    if (this.recordingLabel) {
      this.recordingLabel.set_text("Processing...");
    }

    // Update the icon to show processing
    if (this.recordingIcon) {
      this.recordingIcon.set_text("🧠");
    }

    // Update instructions
    if (this.instructionLabel) {
      this.instructionLabel.set_text(
        "Transcribing your speech...\nPress Escape to cancel."
      );
    }

    // Hide the stop button but keep cancel button visible
    if (this.stopButton) {
      this.stopButton.hide();
    }
    if (this.cancelButton) {
      this.cancelButton.show();
      this.cancelButton.set_label("Cancel Processing");
    }

    // Stop the timer
    this.stopTimer();

    // Hide progress bar during processing
    if (this.progressContainer) {
      this.progressContainer.hide();
    }
  }

  startTimer() {
    this.startTime = Date.now();
    this.elapsedTime = 0;

    // Update immediately
    this.updateTimeDisplay();

    // Clean up existing timer before creating new one
    if (this.timerInterval) {
      GLib.Source.remove(this.timerInterval);
      this.timerInterval = null;
    }

    // Start interval timer to update every second
    this.timerInterval = GLib.timeout_add(GLib.PRIORITY_DEFAULT, 1000, () => {
      if (this.startTime) {
        this.updateTimeDisplay();

        if (this.elapsedTime < this.maxDuration) {
          return GLib.SOURCE_CONTINUE;
        }
      }
      // GLib destroys the source once we return SOURCE_REMOVE. Forget its id so
      // stopTimer() does not remove a dead source, which logged a GLib-CRITICAL
      // on every recording that ran to its full duration.
      this.timerInterval = null;
      return GLib.SOURCE_REMOVE;
    });
  }

  stopTimer() {
    if (this.timerInterval) {
      GLib.source_remove(this.timerInterval);
      this.timerInterval = null;
    }
    this.startTime = null;
  }

  _copyToClipboard(text) {
    try {
      // Use St.Clipboard for proper GNOME Shell clipboard integration
      const clipboard = St.Clipboard.get_default();
      clipboard.set_text(St.ClipboardType.CLIPBOARD, text);
      log.debug("✅ Text copied to clipboard successfully");

      return true;
    } catch (e) {
      console.error(`❌ Error copying to clipboard: ${e}`);
      return false;
    }
  }

  showPreview(text) {
    this.isPreviewMode = true;
    this.transcribedText = text;

    log.debug(`Showing preview with text: "${text}"`);
    this.waveform?.stop();

    // Check if we're on Wayland
    const isWayland = isWaylandCompositor();

    // Update UI for preview mode - change icon and label
    if (this.recordingIcon) {
      this.recordingIcon.set_text("📝");
    }
    if (this.recordingLabel) {
      this.recordingLabel.set_text("Review");
    }

    // Update instructions
    if (this.instructionLabel) {
      this.instructionLabel.set_text(
        isWayland
          ? "Review the transcribed text below. Text insertion is not available on Wayland."
          : "Review the transcribed text below."
      );
    }

    // Hide progress container
    if (this.progressContainer) {
      this.progressContainer.hide();
    }

    // Hide processing buttons
    if (this.stopButton) {
      this.stopButton.hide();
    }
    if (this.cancelButton) {
      this.cancelButton.hide();
    }

    this.container.set_style(`
      background-color: ${COLORS.TRANSPARENT_BLACK_85};
      border-radius: ${STYLES.DIALOG_BORDER_RADIUS};
      padding: ${STYLES.DIALOG_PADDING};
      border: ${STYLES.DIALOG_BORDER};
      min-width: 700px;
      max-width: 900px;
    `);

    // Re-center after resize
    const monitor = Main.layoutManager.primaryMonitor;
    this.centerTimeoutId = centerWidgetOnMonitor(this.container, monitor, {
      fallbackWidth: 585,
      fallbackHeight: 400,
      existingTimeoutId: this.centerTimeoutId,
      onComplete: () => (this.centerTimeoutId = null),
    });

    // Add text display for editing
    const textEntry = new St.Entry({
      text: text,
      style: `
        background-color: rgba(255, 255, 255, 0.1);
        border: 2px solid ${COLORS.SECONDARY};
        border-radius: 8px;
        color: ${COLORS.WHITE};
        font-size: 16px;
        padding: 15px;
        margin: 10px 0;
        width: 500px;
        caret-color: ${COLORS.PRIMARY};
      `,
      can_focus: true,
      reactive: true,
    });

    // Make it behave like multiline
    const clutterText = textEntry.get_clutter_text();
    clutterText.set_line_wrap(true);
    clutterText.set_line_wrap_mode(2); // PANGO_WRAP_WORD
    clutterText.set_single_line_mode(false);
    clutterText.set_activatable(false);

    this.container.add_child(textEntry);

    // Focus the text entry after a short delay and select all text
    if (this.focusTimeoutId) {
      GLib.Source.remove(this.focusTimeoutId);
    }
    this.focusTimeoutId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, 100, () => {
      clutterText.set_selection(0, text.length);
      this.focusTimeoutId = null;
      return false;
    });

    // Create new button box for preview
    const buttonBox = createHorizontalBox();
    buttonBox.set_x_align(Clutter.ActorAlign.CENTER);

    // Only show insert button on X11
    let insertButton = null;
    if (!isWayland && this.allowInsert) {
      insertButton = createHoverButton(
        "Insert Text",
        COLORS.SUCCESS,
        "#34ce57"
      );

      insertButton.connect("clicked", () => {
        const finalText = textEntry.get_text();
        this.close();
        this.onInsert?.(finalText);
      });
    }

    const copyButton = createHoverButton(
      isWayland ? "Copy" : "Copy Only",
      COLORS.INFO,
      "#0077ee"
    );
    const cancelButton = createHoverButton(
      "Cancel",
      COLORS.SECONDARY,
      COLORS.DARK_GRAY
    );

    copyButton.connect("clicked", () => {
      // Copy to clipboard and close
      const finalText = textEntry.get_text();
      log.debug(`Copying text to clipboard: "${finalText}"`);

      // Copy to clipboard using our own method
      this._copyToClipboard(finalText);

      this.close();
      this.onCancel?.();
    });

    // Set focus on copy button so Enter key works
    if (this.buttonFocusTimeoutId) {
      GLib.Source.remove(this.buttonFocusTimeoutId);
    }
    this.buttonFocusTimeoutId = GLib.timeout_add(
      GLib.PRIORITY_DEFAULT,
      150,
      () => {
        copyButton.grab_key_focus();
        this.buttonFocusTimeoutId = null;
        return false;
      }
    );

    cancelButton.connect("clicked", () => {
      this.close();
      this.onCancel?.();
    });

    // Add buttons based on platform
    if (insertButton) {
      buttonBox.add_child(insertButton);
    }
    buttonBox.add_child(copyButton);
    buttonBox.add_child(cancelButton);

    this.container.add_child(buttonBox);

    // Add keyboard hint
    const keyboardHint = new St.Label({
      text: "Press Enter to copy • Escape to cancel",
      style: `font-size: 12px; color: ${COLORS.DARK_GRAY}; text-align: center; margin-top: 10px;`,
    });
    this.container.add_child(keyboardHint);

    // Update keyboard handling for preview mode
    this.modalBarrier.disconnect(this.keyboardHandlerId);
    this.keyboardHandlerId = this.modalBarrier.connect(
      "key-press-event",
      (actor, event) => {
        const keyval = event.get_key_symbol();
        if (keyval === Clutter.KEY_Escape) {
          this.close();
          this.onCancel?.();
          return Clutter.EVENT_STOP;
        } else if (
          keyval === Clutter.KEY_Return ||
          keyval === Clutter.KEY_KP_Enter
        ) {
          // Enter copies to clipboard and closes modal (default action)
          const finalText = textEntry.get_text();
          log.debug(`Copying text to clipboard (Enter key): "${finalText}"`);
          this._copyToClipboard(finalText);
          this.close();
          this.onCancel?.();
          return Clutter.EVENT_STOP;
        }
        return Clutter.EVENT_PROPAGATE;
      }
    );
  }

  showError(message) {
    log.warn(`Showing error: ${message}`);
    this.waveform?.stop();

    // Update the recording label to show error
    if (this.recordingLabel) {
      this.recordingLabel.set_text("Error");
      this.recordingLabel.set_style(
        `font-size: 20px; font-weight: bold; color: ${COLORS.DANGER};`
      );
    }

    // Update the icon to show error
    if (this.recordingIcon) {
      this.recordingIcon.set_text("❌");
    }

    // Update instructions to show error message
    if (this.instructionLabel) {
      this.instructionLabel.set_text(`${message}\nPress Escape to close.`);
      this.instructionLabel.set_style(
        `font-size: 16px; color: ${COLORS.DANGER}; text-align: center;`
      );
    }

    // Hide the stop button and progress bar
    if (this.stopButton) {
      this.stopButton.hide();
    }
    if (this.progressContainer) {
      this.progressContainer.hide();
    }

    // Show only cancel button
    if (this.cancelButton) {
      this.cancelButton.show();
      this.cancelButton.set_label("Close");
    }

    // Stop the timer
    this.stopTimer();
  }

  open() {
    log.debug("Opening DBus recording dialog");

    try {
      // Add to UI
      Main.layoutManager.addTopChrome(this.modalBarrier);

      // Set barrier to cover entire screen
      const monitor = Main.layoutManager.primaryMonitor;
      this.modalBarrier.set_position(monitor.x, monitor.y);
      this.modalBarrier.set_size(monitor.width, monitor.height);

      // Center the dialog container
      // This function can be called multiple times; clear any existing center timeout first.
      if (this.centerTimeoutId) {
        GLib.Source.remove(this.centerTimeoutId);
        this.centerTimeoutId = null;
      }
      this.centerTimeoutId = centerWidgetOnMonitor(this.container, monitor, {
        fallbackWidth: 450,
        fallbackHeight: 300,
        onComplete: () => (this.centerTimeoutId = null),
      });

      this.modalBarrier.show();

      // Start the timer
      this.startTimer();

      // Focus solution with improved Wayland compatibility
      // Clean up existing focus timeout before creating new one
      if (this.openFocusTimeoutId) {
        GLib.Source.remove(this.openFocusTimeoutId);
        this.openFocusTimeoutId = null;
      }

      this.openFocusTimeoutId = GLib.timeout_add(
        GLib.PRIORITY_DEFAULT,
        100,
        () => {
          try {
            // Only attempt focus grab if the modal is still valid and has a parent
            if (
              this.modalBarrier?.get_parent &&
              this.modalBarrier.get_parent()
            ) {
              // On Wayland, focus management is more restricted
              // Try the safer approach first
              if (this.modalBarrier.grab_key_focus) {
                this.modalBarrier.grab_key_focus();
                log.debug("Focus grabbed using grab_key_focus");
              }

              // Only try global.stage.set_key_focus on X11 or as fallback
              const isWayland = isWaylandCompositor();
              if (!isWayland && global.stage?.set_key_focus) {
                global.stage.set_key_focus(this.modalBarrier);
                log.debug("Focus set using global.stage.set_key_focus");
              }
            }
          } catch (error) {
            log.debug(
              "Failed to set focus (this is non-critical):",
              error.message
            );
            // Continue without focus if it fails - this is not critical for functionality
          }
          this.openFocusTimeoutId = null;
          return false;
        }
      );
    } catch (error) {
      console.error("Error opening recording dialog:", error);
      if (this.modalBarrier) {
        // Keep behavior: remove from chrome only (no destroy) on open failure.
        cleanupChromeWidget(this.modalBarrier, { destroy: false });
      }
      throw error;
    }
  }

  close() {
    log.debug("Closing DBus recording dialog");

    // Prevent multiple cleanup attempts
    if (!this.modalBarrier) {
      log.debug("Modal already cleaned up");
      return;
    }

    // Levels can still arrive after close (e.g. while a cancel is in flight)
    // and must not touch the destroyed bars.
    this.waveform?.stop();

    try {
      // Stop timer first
      this.stopTimer();

      // Clean up timeout sources
      if (this.focusTimeoutId) {
        GLib.Source.remove(this.focusTimeoutId);
        this.focusTimeoutId = null;
      }
      if (this.buttonFocusTimeoutId) {
        GLib.Source.remove(this.buttonFocusTimeoutId);
        this.buttonFocusTimeoutId = null;
      }
      if (this.openFocusTimeoutId) {
        GLib.Source.remove(this.openFocusTimeoutId);
        this.openFocusTimeoutId = null;
      }
      if (this.cleanupTimeoutId) {
        GLib.Source.remove(this.cleanupTimeoutId);
        this.cleanupTimeoutId = null;
      }
      if (this.delayedCleanupTimeoutId) {
        GLib.Source.remove(this.delayedCleanupTimeoutId);
        this.delayedCleanupTimeoutId = null;
      }
      if (this.centerTimeoutId) {
        GLib.Source.remove(this.centerTimeoutId);
        this.centerTimeoutId = null;
      }

      // Safely disconnect signal handlers using a more defensive approach
      if (this.keyboardHandlerId) {
        try {
          // Check if the connection is still valid before disconnecting
          if (this.modalBarrier && this.modalBarrier.disconnect) {
            this.modalBarrier.disconnect(this.keyboardHandlerId);
            log.debug("Keyboard handler disconnected successfully");
          }
        } catch (error) {
          log.debug(
            "Signal handler already disconnected or invalid:",
            error.message
          );
        } finally {
          this.keyboardHandlerId = null;
        }
      }

      // Clean up modal with improved Wayland compatibility
      if (this.modalBarrier) {
        // First, hide the modal to prevent any visual glitches
        try {
          this.modalBarrier.hide();
        } catch (hideError) {
          log.warn("Could not hide modal:", hideError.message);
        }

        // Use timeout to ensure the hide operation completes before destruction
        // This is especially important on Wayland where operations might be asynchronous
        const modal = this.modalBarrier;
        this.modalBarrier = null; // Clear reference immediately to prevent re-entry

        // Detect GNOME version for compatibility adjustments
        const isGNOME48Plus = (() => {
          try {
            const version = Config.PACKAGE_VERSION;
            const major = parseInt(version.split(".")[0], 10);
            return major >= 48;
          } catch (_e) {
            return true; // Assume newer version if detection fails
          }
        })();

        // Cleanup will be done immediately to avoid timeout issues.
        try {
          if (this.cleanupTimeoutId) {
            GLib.Source.remove(this.cleanupTimeoutId);
          }

          cleanupRecordingModal(modal, { isGNOME48Plus });
        } catch (cleanupError) {
          log.warn("Delayed cleanup failed:", cleanupError.message);
        }
      }
    } catch (error) {
      console.error("Error closing recording dialog:", error.message);
      // Always clear the modal reference even if cleanup fails
      this.modalBarrier = null;
    }
  }
}
