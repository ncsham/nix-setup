# awsx: one AWS profile per account behind Okta SAML tiles (awslogin / awsp / awsx).
# Enabled and configured from the private flake input (see flake.nix).
# The same Python code runs on Windows, installed by aws/windows/install.ps1.
{ config, pkgs, lib, ... }:
let
  cfg = config.programs.awsx;

  # awsx.py (commands) imports awsx_okta.py (Okta sign-in, SAML roles, STS) from its own directory.
  awsx = pkgs.runCommand "awsx" { nativeBuildInputs = [ pkgs.makeWrapper pkgs.python3Packages.flake8 ]; } ''
    flake8 --ignore E501 ${./aws/awsx.py} ${./aws/awsx_okta.py}
    install -Dm644 ${./aws/awsx.py} $out/libexec/awsx/awsx.py
    install -Dm644 ${./aws/awsx_okta.py} $out/libexec/awsx/awsx_okta.py
    makeWrapper ${pkgs.python3.interpreter} $out/bin/awsx \
      --add-flags $out/libexec/awsx/awsx.py \
      --prefix PATH : ${lib.makeBinPath [ pkgs.fzf ]}
  '';
in
{
  options.programs.awsx = {
    enable = lib.mkEnableOption "awsx, AWS profiles from Okta SAML tiles";
    oktaUser = lib.mkOption {
      type = lib.types.str;
      description = "Okta username (the Keychain password is stored with `awsx password`).";
    };
    tiles = lib.mkOption {
      type = lib.types.attrsOf lib.types.str;
      description = ''
        Okta AWS tiles: short name -> tile link (Okta dashboard -> tile -> copy link).
        The short name is shown in `awsx ls` and accepted by `awslogin <tile>`.
      '';
    };
  };

  config = lib.mkIf cfg.enable {
    home.packages = [ awsx ];

    # Same file the Windows installer writes.
    home.file.".aws/awsx/config".text = lib.generators.toINI { } {
      okta.user = cfg.oktaUser;
      inherit (cfg) tiles;
    };

    programs.zsh.initContent = ''
      # awsp must be a function so it can export AWS_PROFILE into this shell.
      awsp() {
        local profile
        profile="$(awsx pick "$@")" || return
        export AWS_PROFILE="$profile"
        print -r -- "$profile" >| ~/.awsp
        print -r -- "AWS_PROFILE=$profile"
      }
      awslogin() { awsx login "$@"; }
      _awsp() {
        local -a profiles
        [[ -r ~/.aws/awsx/accounts.tsv ]] && profiles=(''${(f)"$(cut -f1 ~/.aws/awsx/accounts.tsv)"})
        compadd -a profiles
      }
      compdef _awsp awsp
    '';
  };
}
