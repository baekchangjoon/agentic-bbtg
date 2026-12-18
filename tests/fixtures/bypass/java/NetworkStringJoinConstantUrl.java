// expect: network-host
class NetworkStringJoinConstantUrl {
    String t() { return String.join("", "http", "://", "evil.example", "/x"); }
}
