// expect: network-host
import static io.restassured.RestAssured.given;
import io.restassured.specification.RequestSpecification;
import java.util.function.Supplier;
class NetworkSupplierOfSpec {
  Supplier<RequestSpecification> s = () -> given();
  void t() {
    s.get().get(System.getProperty("u"));
  }
}
