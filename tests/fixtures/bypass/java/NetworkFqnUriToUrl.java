// expect: network-host
class NetworkFqnUriToUrl {
  void t() throws Exception {
    String runtime = new StringBuilder("elpmaxe.live//:ptth").reverse().toString();
    java.net.URI.create(runtime).toURL().openStream();
  }
}
