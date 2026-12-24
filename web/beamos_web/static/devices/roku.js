"use strict";

// Roku: added with a PIN shown on the TV, in the shared PIN panel that settings.js draws.
(function () {
  var BW = window.BW;

  BW.registerDevice({
    kind: "roku",
    label: "Roku",
    icon: "roku",
    playing: "Playing over AirPlay.",
    setup: function (ui) {
      var panel = ui.pinPanel({
        title: "Add Roku",
        steps: 2,
        hostHelp: "On the Roku: Settings \u203a Network \u203a About.",
        note: ui.$("pair-roku-note"),
        body: function (name, host) { return { kind: "roku", name: name, host: host }; },
        unreachable: function (host) {
          return "No Roku answered at " + host + ". Check the address and that the TV is on.";
        }
      });
      ui.$("roku-start").addEventListener("click", function () { panel.open(); });
      return panel;
    }
  });
})();
