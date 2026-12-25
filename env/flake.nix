{
  # Reproducible build environment for the probes in this repository.
  #
  # Everything is derived from one pin: logos-chat revision 25f062a (the one
  # probe-rs links). Its own flake.lock fixes logos-delivery (991d9dff,
  # v0.39.1), nixpkgs and rust-overlay, so `reference` here is bit-for-bit
  # the library logos-chat's CI builds. The other variants differ only in the
  # compile-time log level and in the patches from ./patches.
  #
  # Files must be tracked by git (or at least `git add`ed) to be visible to
  # the flake, including new patches.
  description = "stauri-logos-chat: pinned logos-delivery builds with full logging";

  nixConfig = {
    extra-substituters = [ "https://cache.nix.logos.co/public" ];
    extra-trusted-public-keys = [
      # logos-chat flake
      "public:zaDAOkd+E3cQyFm9J7qejQYd9HoLJc1SJvnk68hNWeI="
      # logos-delivery flake
      "public:l4HrXgL4nw246+LBh2SOJyhz64BoGegOYLheT/iIAPU="
    ];
  };

  inputs = {
    logos-chat.url =
      "github:logos-messaging/logos-chat/25f062ab564a81684315aabdde09dd80be50bc0d";
  };

  outputs = { self, logos-chat }:
    let
      system = "x86_64-linux";
      inherit (logos-chat.inputs) nixpkgs rust-overlay logos-delivery;
      lib = nixpkgs.lib;
      pkgs = import nixpkgs {
        inherit system;
        overlays = [ rust-overlay.overlays.default ];
      };

      # Patches are applied in file-name order; only `*.patch` files count.
      patchesIn = dir:
        let
          names = builtins.attrNames (lib.filterAttrs
            (n: t: t == "regular" && lib.hasSuffix ".patch" n)
            (builtins.readDir dir));
        in map (n: dir + "/${n}") (lib.sort (a: b: a < b) names);

      deliveryPatches = patchesIn ./patches/logos-delivery;

      # Same switches as logos-chat's package, except the log level.
      # chronicles_runtime_filtering stays on (set by logos-delivery for the
      # library), so the runtime `logLevel` still narrows what is printed.
      delivery = { level, patches ? [ ] }:
        (logos-delivery.packages.${system}.liblogosdelivery.override {
          enablePostgres = false;
          enableNimDebugDlOpen = false;
          chroniclesLogLevel = level;
        }).overrideAttrs (old: {
          pname = "liblogosdelivery-${lib.toLower level}"
            + lib.optionalString (patches != [ ]) "-patched";
          patches = (old.patches or [ ]) ++ patches;
        });

      rustToolchain =
        pkgs.rust-bin.fromRustupToolchainFile "${logos-chat}/rust_toolchain.toml";
    in
    {
      packages.${system} = {
        # Exactly what logos-chat 25f062a ships: FATAL, logs compiled out.
        liblogosdelivery-reference = logos-chat.packages.${system}.logos-delivery;
        # Same revision with every log statement compiled in.
        liblogosdelivery-trace = delivery { level = "TRACE"; };
        # TRACE plus ./patches/logos-delivery/*.patch (extra logs, fixes).
        liblogosdelivery-trace-patched =
          delivery { level = "TRACE"; patches = deliveryPatches; };
        default = self.packages.${system}.liblogosdelivery-trace;
      };

      # Revisions for the build manifest, read by scripts/env-build.sh.
      pins = {
        logosChat = logos-chat.rev;
        logosDelivery = logos-delivery.rev;
        nixpkgs = nixpkgs.rev;
        rustOverlay = rust-overlay.rev;
        deliveryPatches = map baseNameOf deliveryPatches;
        # Immutable source of the pinned logos-chat, the base for patched builds.
        logosChatSrc = "${logos-chat}";
      };

      devShells.${system}.default = pkgs.mkShell {
        nativeBuildInputs = [
          rustToolchain
          pkgs.pkg-config
          pkgs.cmake
          pkgs.perl
          pkgs.protobuf
          pkgs.patchelf
          pkgs.git
          pkgs.jq
          pkgs.python3
        ];
      };
    };
}
