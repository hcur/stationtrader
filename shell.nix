let
  # We pin to a specific nixpkgs commit for reproducibility.
  # Last updated: 2024-04-29. Check for new commits at https://status.nixos.org.
  pkgs = import (fetchTarball "https://github.com/NixOS/nixpkgs/archive/c6886d43ba48ee635b6fdd0959ce725b4d72efd2.tar.gz") {};
in pkgs.mkShell {
  packages = [
    (pkgs.python3.withPackages (python-pkgs: with python-pkgs; [
      orjson
      pyqt5
      ]
    ))
    pkgs.libsForQt5.qtbase
    pkgs.lato
    pkgs.cantarell-fonts
    pkgs.xvfb-run
  ];
  shellHook = ''
    export QT_PLUGIN_PATH="${pkgs.libsForQt5.qtbase}/lib/qt-5.15.19/plugins"
    export QT_QPA_PLATFORM=xcb
    export QT_LOGGING_RULES="qt.core.settings.warning=false"
  '';
}
