{
  pkgs,
  inputs,
  ...
}: let
  pkgs-unstable = import inputs.nixpkgs-unstable {inherit (pkgs) system;};
in {
  # https://devenv.sh/packages/
  packages = [
    inputs.dagger.packages.${pkgs.system}.dagger
    pkgs.zizmor
    pkgs.prek
    pkgs.git-cliff
    pkgs.just
    pkgs-unstable.uv
    # gofmt for the prek hook on the Go modules.
    pkgs.go
  ];
}
