// expect: script-engine
import static io.restassured.RestAssured.given;
import static org.hamcrest.Matchers.equalTo;
class GPathExtraKeyMatcherPair {
  void t() {
    given().get("/owners/1").then().body("id", equalTo(1), "x.invokeMethod('execute', null)", equalTo(2));
  }
}
