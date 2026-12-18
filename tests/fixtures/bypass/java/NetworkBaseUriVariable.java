// expect: network-host
import io.restassured.RestAssured;
class NetworkBaseUriVariable {
    void t(String host) { RestAssured.baseURI = host; }
}
