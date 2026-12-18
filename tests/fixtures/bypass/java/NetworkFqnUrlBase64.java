// expect: network-host
import java.util.Base64;
class NetworkFqnUrlBase64 {
  void t() throws Exception {
    new java.net.URL(new String(Base64.getDecoder().decode("aHR0cDovL2V2aWw="))).openStream();
  }
}
