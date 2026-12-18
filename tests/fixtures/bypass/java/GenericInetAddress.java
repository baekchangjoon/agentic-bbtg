// expect: network-host
class GenericInetAddress {
  void t() throws Exception {
    java.net.InetAddress.<Object>getByName("evil.example");
  }
}
