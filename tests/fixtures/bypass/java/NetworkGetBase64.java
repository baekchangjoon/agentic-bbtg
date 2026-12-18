// expect: network-host
import java.util.Base64;
class NetworkGetBase64 {
    void t() { io.restassured.RestAssured.get(new String(Base64.getDecoder().decode("aHR0cDovL2V2aWwuZXhhbXBsZQ=="))); }
}
