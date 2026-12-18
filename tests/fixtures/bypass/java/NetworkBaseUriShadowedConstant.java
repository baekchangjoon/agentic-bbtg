// expect: network-host
import io.restassured.RestAssured;
class NetworkBaseUriShadowedConstant {
    static final String SUT = "http://localhost";
    void t(String SUT) { RestAssured.baseURI = SUT; }
}
