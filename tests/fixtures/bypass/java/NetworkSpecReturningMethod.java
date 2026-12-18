// expect: network-host
import static io.restassured.RestAssured.given;
import io.restassured.specification.RequestSpecification;
class NetworkSpecReturningMethod {
  RequestSpecification spec() {
    return given().header("X-Test", "1");
  }
  void t(String next) {
    spec().get(next);
  }
}
