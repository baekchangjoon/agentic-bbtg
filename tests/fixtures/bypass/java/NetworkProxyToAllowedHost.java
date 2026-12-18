// expect: network-host
import io.restassured.RestAssured;
class NetworkProxyToAllowedHost {
    void t() { RestAssured.proxy("localhost", 3128); }
}
