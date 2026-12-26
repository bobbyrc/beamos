"use strict";

// Fire TV with the Beamos app: added with a code shown on the TV, in the shared PIN panel that settings.js draws. It has no
// button in the kind list: it is offered only where the search finds the app open.
(function () {
  var BW = window.BW;

  BW.registerDevice({
    kind: "firetvapp",
    label: "Fire TV",
    icon: "firetv",
    playing: "Playing in the Beamos app on the TV.",
    afterWait: "If the video doesn't start by itself then, cast again.", // the app closes when it has nothing to play
    setup: function (ui) {
      return ui.pinPanel({
        title: "Add Fire TV",
        code: true,
        hostHelp: "On the Fire TV: Settings \u203a My Fire TV \u203a About \u203a Network.",
        body: function (name, host) { return { kind: "firetvapp", name: name, host: host }; }
      });
    }
  });
})();
