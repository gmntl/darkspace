self:
{
  config,
  lib,
  pkgs,
  ...
}:

let
  cfg = config.services.darkspace;
in
{
  options.services.darkspace = {
    enable = lib.mkEnableOption "the darkspace Brightspace MCP server";

    package = lib.mkOption {
      type = lib.types.package;
      default = self.packages.${pkgs.stdenv.hostPlatform.system}.default;
      description = "The darkspace package.";
    };

    url = lib.mkOption {
      type = lib.types.str;
      default = "https://purdue.brightspace.com";
      description = "The URL of the Brightspace site.";
    };

    host = lib.mkOption {
      type = lib.types.str;
      default = "127.0.0.1";
      description = "The address for the HTTP server.";
    };

    port = lib.mkOption {
      type = lib.types.port;
      default = 8765;
      description = "The port for the HTTP server.";
    };

    openFirewall = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = "Open the port in the firewall.";
    };

    tokenFile = lib.mkOption {
      type = lib.types.path;
      description = ''
        A file that contains the bearer token for the HTTP server (32 or more characters).
        Use a secret manager such as agenix or sops-nix. Do not use a path in the Nix store.
      '';
    };

    passkeyFile = lib.mkOption {
      type = lib.types.nullOr lib.types.path;
      default = null;
      description = ''
        A file that contains the passkey as Bitwarden JSON (the output of `bw get item`).
        Use a secret manager. Do not use a path in the Nix store.
      '';
    };

    environment = lib.mkOption {
      type = lib.types.attrsOf lib.types.str;
      default = { };
      description = "More environment variables, for example BRIGHTSPACE_DOWNLOAD_DIR.";
    };
  };

  config = lib.mkIf cfg.enable {
    networking.firewall.allowedTCPPorts = lib.mkIf cfg.openFirewall [ cfg.port ];

    systemd.services.darkspace = {
      description = "darkspace Brightspace MCP server";
      wantedBy = [ "multi-user.target" ];
      wants = [ "network-online.target" ];
      after = [ "network-online.target" ];

      environment = {
        BRIGHTSPACE_URL = cfg.url;
        HOME = "/var/lib/darkspace";
        XDG_STATE_HOME = "/var/lib";
        DARKSPACE_HTTP_TOKEN_FILE = "%d/token";
      }
      // lib.optionalAttrs (cfg.passkeyFile != null) {
        DARKSPACE_PASSKEY_FILE = "%d/passkey";
      }
      // cfg.environment;

      serviceConfig = {
        ExecStart = lib.escapeShellArgs [
          (lib.getExe cfg.package)
          "serve"
          "--http"
          "--host"
          cfg.host
          "--port"
          (toString cfg.port)
        ];
        LoadCredential = [
          "token:${cfg.tokenFile}"
        ]
        ++ lib.optional (cfg.passkeyFile != null) "passkey:${cfg.passkeyFile}";
        DynamicUser = true;
        StateDirectory = "darkspace";
        StateDirectoryMode = "0700";
        Restart = "on-failure";
        RestartSec = 5;

        NoNewPrivileges = true;
        PrivateTmp = true;
        ProtectSystem = "strict";
        ProtectHome = true;
        ProtectKernelTunables = true;
        ProtectKernelModules = true;
        ProtectControlGroups = true;
        RestrictAddressFamilies = [
          "AF_UNIX"
          "AF_INET"
          "AF_INET6"
          "AF_NETLINK"
        ];
        LockPersonality = true;
      };
    };
  };
}
