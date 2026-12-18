// expect: unverifiable-gpath
import static io.restassured.RestAssured.given;
import static org.hamcrest.Matchers.notNullValue;
class GPathLocalVariable {
  void t() {
    String q = "x.invokeMethod('execute', null)";
    given().get("/owners").then().body(q, notNullValue());
  }
}
