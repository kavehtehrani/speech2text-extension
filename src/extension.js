import { Extension } from "resource:///org/gnome/shell/extensions/extension.js";
import { UIManager } from "./lib/uiManager.js";
import { RecordingController } from "./lib/recordingController.js";
import { ServiceManager } from "./lib/serviceManager.js";
import { KeybindingManager } from "./lib/keybindingManager.js";
import { log } from "./lib/resourceUtils.js";

export default class Speech2TextExtension extends Extension {
  constructor(metadata) {
    super(metadata);

    this.settings = null;
    this.uiManager = null;
    this.recordingController = null;
    this.serviceManager = null;
    this.keybindingManager = null;
    this._enabled = false;
  }

  // Synchronous on purpose. GNOME Shell does not await enable(), so anything
  // built after an await could be built after disable() had already run,
  // leaving a panel icon and keybinding behind on a disabled extension.
  enable() {
    log.debug("Enabling Speech2Text extension (D-Bus version)");
    this._enabled = true;
    this.settings = this.getSettings("org.gnome.shell.extensions.speech2text");

    this.serviceManager = new ServiceManager();

    this.uiManager = new UIManager(this);
    this.uiManager.initialize();

    this.recordingController = new RecordingController(
      this.uiManager,
      this.serviceManager
    );
    this.recordingController.initialize();

    this.keybindingManager = new KeybindingManager(this);
    this.keybindingManager.setupKeybinding();

    this._setupSignalHandlers();

    // Connect in the background so the service still starts at login. Not
    // fatal: every recording checks the service again before it starts.
    this.serviceManager
      .initialize()
      .catch((e) => log.debug(`Service warm-up failed, will retry: ${e}`));

    log.debug("Extension enabled successfully");
  }

  // True only while enabled and fully wired. Async paths re-check this after
  // every await, because disable() can run in between.
  _isReady() {
    return Boolean(
      this._enabled &&
        this.settings &&
        this.uiManager &&
        this.serviceManager &&
        this.recordingController
    );
  }

  _setupSignalHandlers() {
    // Drop anything that arrives once disable() has started tearing down.
    const whenReady =
      (handler) =>
      (...args) => {
        if (this._isReady()) handler(...args);
      };

    this.serviceManager.connectSignals({
      onTranscriptionReady: whenReady((recordingId, text) => {
        this.recordingController.handleTranscriptionReady(recordingId, text);
      }),
      onRecordingError: whenReady((recordingId, errorMessage) => {
        this.recordingController.handleRecordingError(
          recordingId,
          errorMessage
        );
      }),
      onRecordingStopped: whenReady((recordingId, reason) => {
        this.recordingController.handleRecordingStopped(recordingId, reason);
      }),
      onAudioLevel: whenReady((recordingId, level) => {
        this.recordingController.handleAudioLevel(recordingId, level);
      }),
    });
  }

  async toggleRecording() {
    try {
      log.debug("=== TOGGLE RECORDING (D-Bus) ===");

      if (!this._isReady()) {
        log.debug("Extension is not enabled, ignoring toggle");
        return;
      }

      const serviceStatus = await this.serviceManager.ensureServiceAvailable();
      if (!this._isReady()) return;

      if (!serviceStatus.available) {
        this.uiManager.showServiceSetupDialog(
          serviceStatus.error || "Speech-to-text service is not available"
        );
        return;
      }

      await this.recordingController.toggleRecording(this.settings);
    } catch (error) {
      console.error("Error in toggleRecording:", error);
    }
  }

  disable() {
    log.debug("Disabling Speech2Text extension (D-Bus version)");

    // Cleared first so in-flight async work bails out instead of touching shell
    // state on the way down.
    this._enabled = false;

    // Clean up components in reverse order of initialization
    if (this.keybindingManager) {
      this.keybindingManager.cleanup();
      this.keybindingManager = null;
    }

    if (this.recordingController) {
      log.debug("Cleaning up recording controller");
      this.recordingController.cleanup();
      this.recordingController = null;
    }

    if (this.uiManager) {
      log.debug("Cleaning up UI manager");
      this.uiManager.cleanup();
      this.uiManager = null;
    }

    if (this.serviceManager) {
      this.serviceManager.destroy();
      this.serviceManager = null;
    }

    // Clear settings reference
    this.settings = null;
  }
}
