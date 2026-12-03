{
  pkgs,
  inputs,
  ...
}: let
  pkgs-unstable = import inputs.nixpkgs-unstable {inherit (pkgs) system;};
  # dagger/nix only packages stable releases; track the 1.0 betas until 1.0.0 lands there.
  dagger = inputs.dagger.packages.${pkgs.system}.dagger.overrideAttrs (_: let
    version = "1.0.0-beta.31";
    platform =
      {
        x86_64-linux = "linux_amd64";
        aarch64-linux = "linux_arm64";
        x86_64-darwin = "darwin_amd64";
        aarch64-darwin = "darwin_arm64";
      }.${
        pkgs.system
      };
  in {
    inherit version;
    src = pkgs.fetchurl {
      url = "https://dl.dagger.io/dagger/releases/${version}/dagger_v${version}_${platform}.tar.gz";
      sha256 =
        {
          linux_amd64 = "c5befd46d137224dead9419c346927026d5dceb7707e7a5f26d867432015d2d0";
          linux_arm64 = "f4ab111e9e0715068c64a8754fd83829d7d5c28d47c20a0e7e254608cb985ba8";
          darwin_amd64 = "25e54053a909ca2d13756c34094bf7f9b9e8fd64d8fe8fbac7e14e46c7579a08";
          darwin_arm64 = "36bca560333ba784964800556ed957b7b1027fd77460674d6f8528a4e682963b";
        }.${
          platform
        };
    };
  });
in {
  # https://devenv.sh/packages/
  packages = [
    dagger
    pkgs.zizmor
    pkgs.prek
    pkgs.git-cliff
    pkgs.just
    pkgs-unstable.uv
    # gofmt for the prek hook on the Go modules.
    pkgs.go
  ];
}
