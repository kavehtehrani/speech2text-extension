import Clutter from "gi://Clutter";
import St from "gi://St";

import { COLORS, WAVEFORM } from "./constants.js";

// Scrolling microphone level display: one bar per level from the service,
// newest on the right. It stays hidden until the first level arrives, so a
// service that does not send levels shows nothing rather than a flat line
// that looks like a dead microphone.
export class Waveform {
  constructor() {
    this.actor = new St.BoxLayout({
      style: `spacing: ${WAVEFORM.BAR_SPACING}px; height: ${WAVEFORM.MAX_BAR_HEIGHT}px;`,
      x_align: Clutter.ActorAlign.CENTER,
      visible: false,
    });

    this._levels = new Array(WAVEFORM.BAR_COUNT).fill(0);
    this._bars = this._levels.map(() => {
      const bar = new St.Widget({
        style: `
          width: ${WAVEFORM.BAR_WIDTH}px;
          border-radius: ${WAVEFORM.BAR_WIDTH / 2}px;
          background-color: ${COLORS.PRIMARY};
        `,
        y_align: Clutter.ActorAlign.CENTER,
      });
      this.actor.add_child(bar);
      return bar;
    });
    this._stopped = false;
    this._render();
  }

  // level: 0..1
  push(level) {
    if (this._stopped) return;
    this._levels.shift();
    this._levels.push(Math.min(1, Math.max(0, Number(level) || 0)));
    this._render();
    this.actor.show();
  }

  // Recording is over: hide, and ignore any levels still in flight.
  stop() {
    this._stopped = true;
    this.actor.hide();
  }

  _render() {
    const range = WAVEFORM.MAX_BAR_HEIGHT - WAVEFORM.MIN_BAR_HEIGHT;
    this._bars.forEach((bar, i) => {
      bar.set_height(Math.round(WAVEFORM.MIN_BAR_HEIGHT + this._levels[i] * range));
    });
  }
}
