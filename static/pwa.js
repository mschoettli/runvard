window.isRunvardStandalone = function () {
  return window.navigator.standalone === true || window.matchMedia('(display-mode: standalone)').matches;
};
