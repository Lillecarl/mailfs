# VM tests on vivarium, nixidae's runner.
#
#   nix build --file . vmTests.isolation                         # the verdict
#   nix run --file . vmTests.isolation.driverDebug -- --out DIR  # by hand
#
# MAILFS_VIVARIUM, under --impure, points at a vivarium checkout instead of
# the locked nixidae.
#
# Guests build from mailfs's own nixpkgs, the set the package and modules
# ship against, not vivarium's default pin. The cost is one UML kernel build
# per nixpkgs bump. vivarium's pin had Dovecot 2.3, whose NixOS module
# renders `protocols` in a form 2.3 rejects.
{ nixidae, pkgs }:

let
  elsewhere = builtins.getEnv "MAILFS_VIVARIUM";
  vivarium = import (if elsewhere != "" then /. + elsewhere else nixidae + "/vivarium") {
    inherit pkgs;
  };
  secret = "/var/lib/secrets/mail";
in
{
  isolation = vivarium.lib.mkTest {
    name = "mailfs-isolation";
    phases.isolation = {
      script = ../tests/vm/isolation.py;
      after = [ "boot" ];
    };
    phases.offline = {
      script = ../tests/vm/offline.py;
      after = [ "isolation" ];
    };
    phases.search = {
      script = ../tests/vm/search.py;
      after = [ "offline" ];
    };
    phases.drafts = {
      script = ../tests/vm/drafts.py;
      after = [ "search" ];
    };
    phases.sieve = {
      script = ../tests/vm/sieve.py;
      after = [ "drafts" ];
    };
    # Last: it kills mailfs, and phases without an ordering may run at once.
    phases.crash = {
      script = ../tests/vm/crash.py;
      after = [ "sieve" ];
    };
    nodes.machine =
      { config, pkgs, ... }:
      {
        imports = [ ./nixos-module.nix ];
        vivarium.memory = "1024M";

        users.users = {
          alice.isNormalUser = true;
          bob.isNormalUser = true;
          mailuser = {
            isNormalUser = true;
            password = "imap-secret";
          };
        };

        services.dovecot2 = {
          enable = true;
          # The module still defaults to 2.3, which this nixpkgs refuses as
          # insecure (end of life).
          package = pkgs.dovecot;
          enablePAM = true;
          settings = {
            dovecot_config_version = config.services.dovecot2.package.version;
            dovecot_storage_version = config.services.dovecot2.package.version;
            protocols.imap = true;
            protocols.sieve = true;
            mail_driver = "maildir";
            mail_path = "~/Maildir";
            "sieve_script personal" = {
              driver = "file";
              path = "~/sieve";
              active_path = "~/.dovecot.sieve";
            };
          };
        };
        # The module loads Pigeonhole from systemPackages.
        environment.systemPackages = [
          config.services.dovecot2.package
          pkgs.dovecot_pigeonhole
          pkgs.vim
        ];

        # Root-only, as sops-nix would leave it. Plaintext in the store, which
        # is fine for a test password and nothing else.
        systemd.tmpfiles.settings.secret.${secret}.f = {
          user = "root";
          group = "root";
          mode = "0400";
          argument = "imap-secret";
        };

        services.mailfs = {
          enable = true;
          allowedUsers = [ "alice" ];
          accounts.local = {
            user = "mailuser";
            # compose() wants an address; the login name alone is not one.
            from = "mailuser@localhost";
            imap = {
              host = "127.0.0.1";
              port = 143;
              tls = "plain";
            };
            smtp = {
              host = "127.0.0.1";
              port = 25;
              tls = "plain";
            };
            sieve = {
              enable = true;
              tls = "plain";
            };
            passwordCredentialFile = secret;
          };
        };
        # Ordering only, no `wants`: the offline phase starts mailfs with
        # Dovecot stopped, and a `wants` would start Dovecot with it.
        systemd.services.mailfs.after = [ "dovecot.service" ];
      };
  };
}
