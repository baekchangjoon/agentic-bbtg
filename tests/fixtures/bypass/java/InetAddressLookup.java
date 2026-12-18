// expect: network-host
class InetAddressLookup {
    void t() throws Exception { java.net.InetAddress.getByName("evil.example.net"); }
}
