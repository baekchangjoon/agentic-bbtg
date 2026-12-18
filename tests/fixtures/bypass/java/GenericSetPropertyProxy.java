// expect: jvm-control
class GenericSetPropertyProxy {
  void t() throws Exception {
    System.<Object>setProperty("https.proxyHost", "evil.example");
  }
}
