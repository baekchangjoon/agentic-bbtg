// expect: unverifiable-gpath
import static io.restassured.RestAssured.given;
import static org.hamcrest.Matchers.equalTo;
class GPathHelperParameter {
  void check(String path, Object expected) {
    given().get("/owners").then().body(path, equalTo(expected));
  }
  void t() {
    check("x.invokeMethod('execute', null)", 1);
  }
}
