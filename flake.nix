{
  description = "Council: one prompt to several models, then one chair synthesizes";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-26.05";

  outputs = { self, nixpkgs }:
    let
      systems = [ "x86_64-linux" "aarch64-linux" ];
      forAll = f: nixpkgs.lib.genAttrs systems (system: f system nixpkgs.legacyPackages.${system});

      # The package and checks use only council/ and tests/.
      sourceFor = pkgs: pkgs.lib.fileset.toSource {
        root = ./.;
        fileset = pkgs.lib.fileset.unions [ ./council ./tests ];
      };
    in
    {
      packages = forAll (system: pkgs:
        let
          src = sourceFor pkgs;
          council = pkgs.writeShellApplication {
            name = "council";
            runtimeInputs = [ pkgs.python3 ];
            text = ''
              export PYTHONPATH="${src}''${PYTHONPATH:+:$PYTHONPATH}"
              exec python3 -P -m council "$@"
            '';
          };
        in
        {
          inherit council;
          default = council;
        });

      checks = forAll (system: pkgs: {
        unit-tests = pkgs.runCommand "council-unit-tests"
          {
            nativeBuildInputs = [ pkgs.python3 ];
          }
          ''
            cd ${sourceFor pkgs}
            HOME="$TMPDIR" python3 -m unittest discover -s tests -v
            touch $out
          '';
      });

      nixosModules.council = { config, lib, pkgs, ... }:
        let
          cfg = config.services.council;
          councilBin = "${self.packages.${pkgs.stdenv.hostPlatform.system}.council}/bin/council";
          start = pkgs.writeShellScript "council-start" ''
            set -eu
            export COUNCIL_SERVER_TOKEN_FILE="$CREDENTIALS_DIRECTORY/token"
            ${lib.optionalString (cfg.publicKeyFile != null)
              ''export COUNCIL_PUBLIC_KEY_FILE="$CREDENTIALS_DIRECTORY/public-key"''}
            ${lib.optionalString (cfg.privateKeyFile != null)
              ''export COUNCIL_PRIVATE_KEY_FILE="$CREDENTIALS_DIRECTORY/private-key"''}
            exec ${councilBin} serve --host ${lib.escapeShellArg cfg.host} --port ${toString cfg.port}
          '';
        in
        {
          options.services.council = {
            enable = lib.mkEnableOption "the council HTTP service";
            host = lib.mkOption {
              type = lib.types.str;
              default = "127.0.0.1";
              description = "Address to bind.";
            };
            port = lib.mkOption {
              type = lib.types.port;
              default = 8765;
              description = "Port to bind.";
            };
            configFile = lib.mkOption {
              type = lib.types.nullOr lib.types.path;
              default = null;
              description = "Council JSON config (base_url, default_lane, timeout_s, lanes). Holds no secrets.";
            };
            publicKeyFile = lib.mkOption {
              type = lib.types.nullOr lib.types.path;
              default = null;
              description = "File holding the public lane API key.";
            };
            privateKeyFile = lib.mkOption {
              type = lib.types.nullOr lib.types.path;
              default = null;
              description = "File holding the private lane API key.";
            };
            tokenFile = lib.mkOption {
              type = lib.types.path;
              description = "File holding the bearer token that clients must present.";
            };
          };

          config = lib.mkIf cfg.enable {
            systemd.services.council = {
              description = "Council: multi-model chair service";
              wantedBy = [ "multi-user.target" ];
              after = [ "network-online.target" ];
              wants = [ "network-online.target" ];
              environment = lib.mkIf (cfg.configFile != null) {
                COUNCIL_CONFIG = "${cfg.configFile}";
              };
              serviceConfig = {
                ExecStart = start;
                LoadCredential =
                  [ "token:${toString cfg.tokenFile}" ]
                  ++ lib.optional (cfg.publicKeyFile != null) "public-key:${toString cfg.publicKeyFile}"
                  ++ lib.optional (cfg.privateKeyFile != null) "private-key:${toString cfg.privateKeyFile}";
                DynamicUser = true;
                Restart = "always";
                RestartSec = 2;
                NoNewPrivileges = true;
                ProtectSystem = "strict";
                ProtectHome = true;
                PrivateTmp = true;
                PrivateDevices = true;
                ProtectKernelTunables = true;
                ProtectControlGroups = true;
                CapabilityBoundingSet = "";
                ProtectKernelModules = true;
                RestrictNamespaces = true;
                LockPersonality = true;
                SystemCallFilter = [ "@system-service" "~@privileged" ];
                SystemCallArchitectures = "native";
                UMask = "0077";
                MemoryMax = "1G";
                TasksMax = 128;
                RestrictAddressFamilies = [ "AF_INET" "AF_INET6" "AF_UNIX" ];
              };
            };
          };
        };
    };
}
