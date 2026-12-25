"use strict";

// Apple TV: added with a PIN shown on the TV, in the shared PIN panel that settings.js draws.
(function () {
  var BW = window.BW;

  BW.registerDevice({
    kind: "appletv",
    label: "Apple TV",
    icon: "appletv",
    playing: "Playing over AirPlay.",
    setup: function (ui) {
      var panel = ui.pinPanel({
        title: "Add Apple TV",
        pins: 2,
        note: ui.$("pair-appletv-note"),
        hostHelp: "On the Apple TV: Settings \u203a Network.",
        body: function (name, host) { return { name: name, host: host }; }
      });
      ui.$("pair-start").addEventListener("click", function () { panel.open(); });
      return panel;
    }
  });
})();
