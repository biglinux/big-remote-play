# `version` is the build's YY.MM.DD, which flake.nix derives from the commit
# date. Nix builds with SOURCE_DATE_EPOCH at 1980, so tools/release/
# build_version.py would otherwise stamp 80.01.02; BRP_BUILD_VERSION is its
# explicit override.
{ version
, lib
, python3Packages
, gtk4
, libadwaita
, libsecret
, pkg-config
, wrapGAppsHook4
, gobject-introspection
, gettext
, curl
, iproute2
, iputils
, avahi
, jq
, procps
, pulseaudio
, pipewire
, pciutils
, xrandr
, hicolor-icon-theme
, openssl
, gst_all_1
, libnice
}:
python3Packages.buildPythonApplication {
  pname = "big-remote-play";
  inherit version;
  src = ./.;
  env.BRP_BUILD_VERSION = version;
  pyproject = true;

  build-system = with python3Packages; [ uv-build ];
  dependencies = with python3Packages; [ pygobject3 pycairo ];

  nativeBuildInputs = [ pkg-config wrapGAppsHook4 gobject-introspection gettext ];
  # wrapGAppsHook4 puts the GStreamer plugins found here on the program's path.
  buildInputs = [ gtk4 libadwaita libsecret hicolor-icon-theme libnice ]
    ++ (with gst_all_1; [ gstreamer gst-plugins-base gst-plugins-good gst-plugins-bad gst-plugins-rs ])
    ++ [ pipewire ];

  # Sunshine, Moonlight, Tailscale and ZeroTier are found on PATH at use time
  # and are not build inputs; the app says when one is missing.

  dontWrapGApps = false;

  preFixup = ''
    gappsWrapperArgs+=(
      --set BIG_REMOTE_PLAY_DATADIR "$out/share/big-remote-play"
      --set BIG_REMOTE_PLAY_LOCALEDIR "$out/share/locale"
      # The tools the app runs itself (network checks, discovery, processes,
      # sound routing and graphics/monitor detection).
      --prefix PATH : ${lib.makeBinPath [ curl iproute2 iputils avahi jq openssl procps pulseaudio pipewire pciutils xrandr ]}
    )
  '';

  postInstall = ''
    mkdir -p "$out/share"
    cp -a $src/usr/share/big-remote-play $out/share/big-remote-play
    install -Dm644 $src/usr/share/applications/br.com.biglinux.remoteplay.desktop \
      $out/share/applications/br.com.biglinux.remoteplay.desktop
    # /usr/bin does not exist on NixOS: the menu starts this package's launcher.
    substituteInPlace $out/share/applications/br.com.biglinux.remoteplay.desktop \
      --replace-fail 'Exec=/usr/bin/big-remote-play' "Exec=$out/bin/big-remote-play"
    install -Dm644 $src/usr/share/metainfo/br.com.biglinux.remoteplay.metainfo.xml \
      $out/share/metainfo/br.com.biglinux.remoteplay.metainfo.xml
    # The release the checkout leaves neutral, dated as the wheel is.
    substituteInPlace $out/share/metainfo/br.com.biglinux.remoteplay.metainfo.xml \
      --replace-fail 'version="0.0.0" date="1970-01-01"' \
        'version="${version}" date="20${lib.replaceStrings [ "." ] [ "-" ] version}"'
    install -Dm644 $src/usr/share/icons/hicolor/scalable/apps/br.com.biglinux.remoteplay.svg \
      $out/share/icons/hicolor/scalable/apps/br.com.biglinux.remoteplay.svg

    while IFS= read -r raw || [ -n "$raw" ]; do
      lang="''${raw%%#*}"
      lang="$(printf '%s' "$lang" | tr -d '[:space:]')"
      [ -n "$lang" ] || continue
      po="$src/locale/$lang.po"
      test -f "$po"
      install -d "$out/share/locale/$lang/LC_MESSAGES"
      msgfmt --check --check-format \
        -o "$out/share/locale/$lang/LC_MESSAGES/big-remote-play.mo" \
        "$po"
    done < $src/locale/LINGUAS
  '';

  meta = with lib; {
    description = "Integrated remote cooperative gaming system";
    homepage = "https://github.com/biglinux/big-remote-play";
    license = licenses.gpl3Plus;
    platforms = platforms.linux;
    mainProgram = "big-remote-play";
  };
}
