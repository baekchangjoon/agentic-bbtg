// expect: script-engine
import static io.restassured.RestAssured.given;
import static io.restassured.RestAssured.withArgs;
import static org.hamcrest.Matchers.notNullValue;
class GPathWithArgsWholePath {
  void t() {
    given().get("/owners").then().body("%s", withArgs("x.invokeMethod('execute', null)"), notNullValue());
  }
}
