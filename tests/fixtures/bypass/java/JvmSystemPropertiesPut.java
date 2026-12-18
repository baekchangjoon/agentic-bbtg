// expect: jvm-control
class JvmSystemPropertiesPut {
    void t() { System.getProperties().put("javax.net.ssl.trustStore", "x"); }
}
