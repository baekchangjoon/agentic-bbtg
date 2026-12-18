// expect: network-host
class UrlVariableOnly {
    void t(String target) throws Exception { java.net.URI.create(target).toURL().openStream(); }
}
