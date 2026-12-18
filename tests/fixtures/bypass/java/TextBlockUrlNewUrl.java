// expect: network-host
class TextBlockUrlNewUrl {
  void t() throws Exception {
    new java.net.URL("""
        http:\
        //evil.example/x""").openStream();
  }
}
